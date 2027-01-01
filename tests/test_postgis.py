"""Database checks and history, on a real PostGIS."""

import uuid
from datetime import UTC, datetime, timedelta

import mapbox_vector_tile
import psycopg
import pytest
from pydantic import TypeAdapter

from gismon.config import AnyCheck
from gismon.probes import Prober


def check(**fields):
    fields = {"timeout": 20, "interval": 60, "dsn_env": "TEST_DSN"} | fields
    return TypeAdapter(AnyCheck).validate_python(fields)


@pytest.fixture
def dsn(database, monkeypatch):
    monkeypatch.setenv("TEST_DSN", database)
    return database


async def test_connectivity(dsn):
    out = await Prober().run(check(type="postgres"))
    assert out.status == "up", out
    assert out.message.startswith("PostgreSQL ")
    assert out.data["postgis"][0] == "3"
    assert out.data["connections"] >= 1


async def test_database_without_postgis(dsn, monkeypatch):
    other = psycopg.conninfo.make_conninfo(dsn, dbname="postgres")
    monkeypatch.setenv("TEST_DSN", other)
    out = await Prober().run(check(type="postgres"))
    assert (out.status, "PostGIS is not installed" in out.message) == ("down", True), out
    assert (await Prober().run(check(type="postgres", require_postgis=False))).status == "up"


async def test_unreachable_database_is_down_and_leaks_no_password(monkeypatch):
    monkeypatch.setenv("TEST_DSN", "postgresql://u:hunter2@127.0.0.1:1/x")
    out = await Prober().run(check(type="postgres", timeout=3))
    assert out.status == "down"
    assert "hunter2" not in out.message
    monkeypatch.delenv("TEST_DSN")
    out = await Prober().run(check(type="postgres"))
    assert "TEST_DSN is not set" in out.message


async def test_checks_cannot_write(dsn):
    from gismon.pgchecks import connect

    async with connect(check(type="tables")) as conn:
        with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
            await conn.execute("CREATE TABLE public.oops (id int)")


async def test_bloat_and_index_problems(dsn):
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute("CREATE SCHEMA gis")
        conn.execute(
            """CREATE TABLE gis.parcel WITH (autovacuum_enabled = false) AS
               SELECT g AS id, g % 7 AS zone, repeat('x', 200) AS note,
                      ST_SetSRID(ST_MakePoint(g % 180, g % 90), 4326) AS geom
               FROM generate_series(1, 20000) AS g"""
        )
        conn.execute("CREATE TABLE gis.tidy AS SELECT * FROM gis.parcel")
        conn.execute("CREATE INDEX tidy_geom_idx ON gis.tidy USING gist (geom)")
        conn.execute("CREATE INDEX parcel_zone_idx ON gis.parcel (zone)")
        with pytest.raises(psycopg.errors.UniqueViolation):
            conn.execute("CREATE UNIQUE INDEX CONCURRENTLY parcel_bad_idx ON gis.parcel (zone)")
        conn.execute("DELETE FROM gis.parcel WHERE id % 10 < 7")
        conn.execute("SELECT pg_stat_force_next_flush()")

    out = await Prober().run(check(type="tables", min_table_mb=1))
    tables = {t["table"]: t for t in out.data["tables"]}
    assert 60 < tables["gis.parcel"]["bloat_pct"] < 80
    assert tables["gis.parcel"]["bloated"]
    assert not tables["gis.tidy"]["bloated"]
    found = {(i["problem"], i["table"], i["index"]) for i in out.data["index_problems"]}
    assert ("invalid", "gis.parcel", "parcel_bad_idx") in found
    assert ("unused", "gis.parcel", "parcel_zone_idx") in found
    assert ("no_spatial_index", "gis.parcel", "geom") in found
    assert not [f for f in found if f[0] == "no_spatial_index" and f[1] == "gis.tidy"]
    assert out.status == "degraded"
    for text in ("bloated: gis.parcel", "invalid index: parcel_bad_idx", "no spatial index"):
        assert text in out.message

    # The same findings on tables too small to matter are listed, but raise no warning.
    quiet = await Prober().run(check(type="tables", min_table_mb=1000))
    assert "bloated" not in quiet.message
    assert "no spatial index" not in quiet.message


def result(at, node="db", status="up", ms=10.0, **more):
    return {
        "kind": "result",
        "id": str(uuid.uuid4()),
        "at": at.isoformat(),
        "node_id": node,
        "check": "http",
        "status": status,
        "latency_ms": ms,
        "message": "m",
        "data": {},
    } | more


def incident(opened, closed=None, severity="critical", node="db"):
    return {
        "kind": "incident",
        "id": str(uuid.uuid4()),
        "node_id": node,
        "check": "http",
        "severity": severity,
        "opened_at": opened.isoformat(),
        "closed_at": closed and closed.isoformat(),
        "message": "m",
    }


async def test_writing_twice_changes_nothing(history):
    now = datetime.now(UTC)
    events = [result(now - timedelta(days=d)) for d in range(3)] + [incident(now)]
    await history.write(events, {"db": "up"})
    await history.write(events, {"db": "up"})
    rows = await history._all("SELECT count(*) AS n FROM monitor.check_result")
    assert rows[0]["n"] == 3
    assert len(await history.incidents(30, 10)) == 1


async def test_late_open_event_does_not_reopen_an_incident(history):
    now = datetime.now(UTC)
    opened = incident(now)
    await history.write([opened | {"closed_at": now.isoformat()}], {})
    await history.write([opened], {})
    assert (await history.incidents(30, 10))[0]["closed_at"] is not None


async def test_old_partitions_are_dropped(history):
    now = datetime.now(UTC)
    await history.write([result(now - timedelta(days=d)) for d in (0, 5, 40, 41)], {})
    assert await history.drop_old(30) == 2
    rows = await history._all("SELECT count(*) AS n FROM monitor.check_result")
    assert rows[0]["n"] == 2


HOUR = timedelta(hours=1)


def watched(start, end):
    """A result every five minutes."""
    steps = int((end - start) / timedelta(minutes=5))
    return [result(start + timedelta(minutes=5) * i) for i in range(steps + 1)]


@pytest.fixture
def slow_nodes(config):
    for node in config.nodes:
        for c in node.checks:
            c.interval = 300
    return config.nodes


async def test_sla_counts_overlapping_outages_once(history, slow_nodes):
    now = datetime.now(UTC)
    await history.write(
        [
            *watched(now - 100 * HOUR, now),
            incident(now - 50 * HOUR, now - 48 * HOUR),
            incident(now - 49 * HOUR, now - 47 * HOUR),  # overlaps: 3 h in total, not 4
            incident(now - 20 * HOUR, now - 10 * HOUR, severity="warning"),  # not downtime
            incident(now - 1 * HOUR),  # still open
            result(now, node="edge-1", status="unknown"),  # nothing was observed
        ],
        {},
    )
    (row,) = await history.sla(30, slow_nodes)
    assert row["node_id"] == "db"
    assert row["outages"] == 2
    assert row["downtime_seconds"] == pytest.approx(4 * 3600, abs=5)
    assert row["availability_pct"] == pytest.approx(96, abs=0.01)
    assert row["coverage_pct"] == pytest.approx(100, abs=0.01)


async def test_sla_leaves_out_time_when_the_monitor_was_off(history, slow_nodes):
    now = datetime.now(UTC)
    await history.write(
        [
            *watched(now - 10 * HOUR, now - 8 * HOUR),
            # Down from one hour before the monitor stopped until one hour after it was back.
            incident(now - 9 * HOUR, now - 3 * HOUR),
            *watched(now - 4 * HOUR, now),
        ],
        {},
    )
    (row,) = await history.sla(30, slow_nodes)
    assert row["outages"] == 1
    assert row["downtime_seconds"] == pytest.approx(2 * 3600, abs=5)
    assert row["availability_pct"] == pytest.approx(100 * 4 / 6, abs=0.1)
    assert row["coverage_pct"] == pytest.approx(60, abs=0.1)


async def test_sla_ignores_time_before_the_first_result(history, slow_nodes):
    now = datetime.now(UTC)
    await history.write([*watched(now - 2 * HOUR, now), incident(now - 240 * HOUR)], {})
    (row,) = await history.sla(30, slow_nodes)
    assert row["availability_pct"] == pytest.approx(0, abs=0.01)
    assert row["downtime_seconds"] == pytest.approx(2 * 3600, abs=5)


async def test_series(history):
    now = datetime.now(UTC)
    await history.write([result(now - timedelta(minutes=m), ms=m) for m in range(1, 180)], {})
    rows = await history.series("db", "http", 2)
    assert 115 <= sum(r["samples"] for r in rows) <= 120
    assert rows == sorted(rows, key=lambda r: r["at"])


async def test_vector_tile(history):
    await history.write([], {"db": "down"})
    tile = mapbox_vector_tile.decode(await history.tile(0, 0, 0))
    nodes = {f["properties"]["id"]: f for f in tile["nodes"]["features"]}
    assert nodes["db"]["properties"]["status"] == "down"
    # Node "db" is at 10°E 50°N. Tile coordinates run up to 4096, and y points north here.
    x, y = nodes["db"]["geometry"]["coordinates"]
    assert (x, y) == (pytest.approx(2162, abs=2), pytest.approx(4096 - 1389, abs=2))
    assert tile["links"]["features"][0]["properties"]["target"] == "db"
    # The link crosses this tile, although neither of its ends is inside it.
    middle = mapbox_vector_tile.decode(await history.tile(4, 9, 5))
    assert "links" in middle and "nodes" not in middle
    assert await history.tile(4, 0, 15) == b""
