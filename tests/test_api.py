"""The HTTP API on a real Redis and PostGIS, and with either of them down."""

from datetime import UTC, datetime

import pytest_asyncio
from prometheus_client.parser import text_string_to_metric_families
from redis.asyncio import Redis

from gismon import state
from gismon.api import create_app
from gismon.outcome import Outcome
from gismon.state import LiveState


def auth(settings, subject):
    return {"Authorization": f"Bearer {settings.token(subject)}"}


@pytest_asyncio.fixture
async def live(redis, config):
    """Node "db" has a critical incident. Node "edge-1" has not been checked yet."""
    live = LiveState(redis)
    web, disk = config.nodes[0].checks
    now = datetime.now(UTC)
    for _ in range(2):
        data = {"tls_expires_at": now.isoformat(), "tables": [{"table": "a.b"}]}
        data["tables"][0] |= {"bloat_pct": None, "dead_pct": 7.5}
        await live.record("db", web, Outcome("down", "HTTP 503", 80.0, data), now)
    await live.record("db", disk, Outcome("up", "20% used", data={"used_pct": 20}), now)
    return live


async def test_live_endpoints(client_for, history, live):
    async with client_for(history) as client:
        nodes = (await client.get("/api/v1/nodes")).json()
        assert [(n["id"], n["status"], n["open_incidents"]) for n in nodes] == [
            ("db", "down", 1),
            ("edge-1", "unknown", 0),
        ]
        # Long lists are only in the detail view.
        assert "tables" not in nodes[0]["checks"]["http"]["data"]
        detail = (await client.get("/api/v1/nodes/db")).json()
        assert detail["checks"]["http"]["data"]["tables"][0]["table"] == "a.b"

        summary = (await client.get("/api/v1/summary")).json()
        assert summary["nodes"] == {"up": 0, "degraded": 0, "down": 1, "unknown": 1}
        assert summary["incidents"][0]["message"] == "HTTP 503"
        assert summary["worker_running"] is False

        down = await client.get("/api/v1/nodes", params={"status": "down", "kind": "server"})
        assert [n["id"] for n in down.json()] == ["db"]
        assert (await client.get("/api/v1/nodes", params={"status": "bad"})).status_code == 422
        assert (await client.get("/api/v1/nodes/none")).status_code == 404


async def test_geojson(client_for, history, live):
    async with client_for(history) as client:
        r = await client.get("/api/v1/nodes.geojson", params={"region": "eu"})
    assert r.headers["content-type"] == "application/geo+json"
    body = r.json()
    assert body["type"] == "FeatureCollection"
    (feature,) = body["features"]
    assert feature["geometry"] == {"type": "Point", "coordinates": [10.0, 50.0]}
    assert feature["properties"]["status"] == "down"


async def test_vector_tiles(client_for, history):
    async with client_for(history) as client:
        r = await client.get("/tiles/nodes/0/0/0.mvt")
        assert r.headers["content-type"] == "application/vnd.mapbox-vector-tile"
        assert r.content
        assert (await client.get("/tiles/nodes/4/0/15.mvt")).status_code == 204
        assert (await client.get("/tiles/nodes/1/2/0.mvt")).status_code == 404
        assert (await client.get("/tiles/nodes/99/0/0.mvt")).status_code == 422


async def test_live_view_works_without_postgis(client_for, dead_history, live):
    async with client_for(dead_history) as client:
        for path in ("nodes", "nodes.geojson", "summary", "incidents", "nodes/db"):
            assert (await client.get(f"/api/v1/{path}")).status_code == 200, path
        ready = await client.get("/readyz")
        assert (ready.status_code, ready.json()["database"]) == (200, "unavailable")
        for path in ("/api/v1/sla", "/api/v1/incidents?status=all", "/tiles/nodes/0/0/0.mvt"):
            r = await client.get(path)
            assert r.status_code == 503, path
            assert "history is unavailable" in r.json()["detail"]
            assert r.headers["retry-after"] == "15"


async def test_without_redis_it_is_alive_but_not_ready(settings, config, dead_history):
    import httpx

    gone = Redis.from_url("redis://127.0.0.1:1/0", decode_responses=True)
    app = create_app(settings, config, gone, dead_history)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://t"
    ) as client:
        assert (await client.get("/healthz")).status_code == 200
        assert (await client.get("/readyz")).status_code == 503
        assert (await client.get("/api/v1/nodes")).status_code == 503


async def test_heartbeat(client_for, history, redis, settings):
    url = "/api/v1/nodes/edge-1/heartbeat"
    good = auth(settings, "edge-1")
    async with client_for(history) as client:
        r = await client.post(url, json={"disk_pct": 40, "queue_depth": 2}, headers=good)
        assert r.status_code == 204
        beat = await LiveState(redis).heartbeat("edge-1")
        assert beat["disk_pct"] == 40
        assert abs(beat["received_at"] - datetime.now(UTC).timestamp()) < 5

        for headers in ({}, auth(settings, "admin"), auth(settings, "db"), {"Authorization": "x"}):
            assert (await client.post(url, json={}, headers=headers)).status_code == 401
        for body in ({"disk_pct": 101}, {"version": "a\0"}, {"received_at": 9e9}, {"x": 1}):
            assert (await client.post(url, json=body, headers=good)).status_code == 422, body
        other = "/api/v1/nodes/{}/heartbeat"
        r = await client.post(other.format("db"), json={}, headers=auth(settings, "db"))
        assert r.status_code == 409
        r = await client.post(other.format("ghost"), json={}, headers=auth(settings, "ghost"))
        assert r.status_code == 404


async def test_check_now_needs_the_admin_token(client_for, history, redis, settings):
    async with client_for(history) as client:
        url = "/api/v1/nodes/db/check"
        assert (await client.post(url, headers=auth(settings, "db"))).status_code == 401
        assert (await client.post(url, headers=auth(settings, "admin"))).status_code == 202
    assert await redis.smembers(state.QUEUE) == {"db"}


async def test_request_limits(client_for, history, settings):
    url, headers = "/api/v1/nodes/edge-1/heartbeat", auth(settings, "edge-1")

    async def chunks():
        yield b"{}"

    async with client_for(history) as client:
        r = await client.post(url, content=b" " * 20000, headers=headers)
        assert r.status_code == 413
        assert (await client.post(url, content=chunks(), headers=headers)).status_code == 411


async def test_metrics(client_for, history, live):
    async with client_for(history) as client:
        await client.get("/tiles/nodes/3/1/1.mvt")
        await client.get("/no/such/path")
        body = (await client.get("/metrics")).text
    samples = {
        (s.name, *sorted(s.labels.items())): s.value
        for family in text_string_to_metric_families(body)
        for s in family.samples
    }

    def value(name, **labels):
        return samples[(name, *sorted(labels.items()))]

    where = {"node": "db", "region": "eu"}
    assert value("gismon_check_up", check="http", **where) == 0
    assert value("gismon_check_status", check="http", **where) == 3
    assert value("gismon_check_latency_seconds", check="http", **where) == 0.08
    assert value("gismon_disk_used_percent", check="disk", **where) == 20
    assert value("gismon_tls_expiry_timestamp_seconds", check="http", **where) > 1.7e9
    assert value("gismon_pg_table_bloat_percent", node="db", table="a.b") == 7.5
    assert value("gismon_open_incidents", node="db", check="http", severity="critical") == 1
    assert value("gismon_worker_up") == 0
    # One series for all tiles, and one for every unknown path.
    routes = {dict(k[1:])["route"] for k in samples if k[0] == "gismon_http_requests_total"}
    assert "/tiles/nodes/{z}/{x}/{y}.mvt" in routes
    assert not [r for r in routes if "/3/" in r or "no/such" in r]


async def test_headers_and_page(client_for, history):
    async with client_for(history) as client:
        r = await client.get("/", headers={"X-Request-ID": "abc-123"})
        assert r.status_code == 200
        assert r.headers["x-request-id"] == "abc-123"
        assert "default-src 'self'" in r.headers["content-security-policy"]
        bad = await client.get("/healthz", headers={"X-Request-ID": "a b\tc"})
        assert bad.headers["x-request-id"] != "a b\tc"
        for name in ("app.js", "style.css", "vendor/maplibre-gl.mjs", "vendor/land-50m.geojson"):
            assert (await client.get(f"/static/{name}")).status_code == 200, name


async def test_history_endpoints(client_for, history, live):
    async with client_for(history) as client:
        assert (await client.get("/api/v1/nodes/db/checks/http/series")).json() == []
        assert (await client.get("/api/v1/nodes/db/checks/nope/series")).status_code == 404
        assert (await client.get("/api/v1/sla?days=7")).json() == []
        assert len((await client.get("/api/v1/incidents")).json()) == 1
