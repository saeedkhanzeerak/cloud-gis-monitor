"""HTTP API, map tiles, metrics and the map page."""

import logging
import re
import time
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from importlib.resources import files
from typing import Annotated, Literal

import psycopg
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Path, Query, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from fastapi.staticfiles import StaticFiles
from psycopg_pool import PoolTimeout
from pydantic import BaseModel, ConfigDict, Field
from redis.asyncio import Redis
from redis.exceptions import RedisError
from starlette.middleware.gzip import GZipMiddleware

from . import __version__, metrics, state
from .config import MonitorConfig, Node, Settings
from .outcome import UNKNOWN, worst
from .state import LiveState
from .store import History

log = logging.getLogger("gismon.api")

STATIC = files("gismon") / "static"
MAX_REQUEST_BYTES = 16 * 1024
REQUEST_ID = re.compile(r"[A-Za-z0-9._-]{1,64}")
PROBE_PATHS = ("/healthz", "/readyz", "/metrics")
SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'self'; img-src 'self' data: blob:; worker-src 'self' blob:; "
        "style-src 'self' 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'; "
        "form-action 'none'; object-src 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}

NodeId = Annotated[str, Path(pattern=r"^[a-z0-9][a-z0-9-]{0,62}$")]
Status = Literal["up", "degraded", "down", "unknown"]
Kind = Literal["server", "edge", "service"]
bearer = HTTPBearer(auto_error=False)
router = APIRouter()


class Heartbeat(BaseModel):
    """What an edge collector reports. See edge/heartbeat.py."""

    model_config = ConfigDict(extra="forbid")

    disk_pct: float | None = Field(default=None, ge=0, le=100)
    queue_depth: int | None = Field(default=None, ge=0, le=10**9)
    version: str | None = Field(default=None, pattern=r"^[\w.+-]{1,40}$")


def authorize(request: Request, subject: str, credentials: HTTPAuthorizationCredentials | None):
    settings: Settings = request.app.state.settings
    if credentials is None or not settings.token_ok(subject, credentials.credentials):
        raise HTTPException(401, "missing or wrong token", {"WWW-Authenticate": "Bearer"})


def live_state(request: Request) -> LiveState:
    return request.app.state.live


def history_db(request: Request) -> History:
    return request.app.state.history


def find_node(request: Request, node_id: NodeId) -> Node:
    if node := request.app.state.config.node(node_id):
        return node
    raise HTTPException(404, "no such node")


Live = Annotated[LiveState, Depends(live_state)]
Db = Annotated[History, Depends(history_db)]
FoundNode = Annotated[Node, Depends(find_node)]
Token = Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]


async def describe(request: Request, live: LiveState) -> list[dict]:
    """Every configured node with its live status."""
    states = await live.checks()
    incidents = await live.open_incidents()
    nodes = []
    for n in request.app.state.config.nodes:
        checks = {
            c.name: {"type": c.type, "status": UNKNOWN, "message": "not checked yet"}
            | states.get(n.id, {}).get(c.name, {})
            for c in n.checks
        }
        latencies = [c["latency_ms"] for c in checks.values() if c.get("latency_ms") is not None]
        nodes.append(
            n.model_dump(exclude={"checks"})
            | {
                "status": worst(c["status"] for c in checks.values()),
                "latency_ms": max(latencies, default=None),
                "open_incidents": sum(i["node_id"] == n.id for i in incidents),
                "checks": checks,
            }
        )
    return nodes


def public_check(check: dict, detail: bool = False) -> dict:
    keys = ("type", "status", "message", "at", "since", "latency_ms", "data")
    shown = {k: check.get(k) for k in keys}
    if not detail:
        shown["data"] = {
            k: v for k, v in (check.get("data") or {}).items() if not isinstance(v, list)
        }
    return shown


@router.get("/healthz", tags=["probes"])
async def healthz() -> dict:
    """Liveness: the process answers. Does not look at Redis or PostGIS."""
    return {"status": "ok", "version": __version__}


@router.get("/readyz", tags=["probes"])
async def readyz(live: Live, db: Db) -> dict:
    """Readiness: fails only without Redis. Without PostGIS the live map still works."""
    await live.redis.ping()
    try:
        await db.ping()
        database = "ok"
    except (psycopg.Error, PoolTimeout):
        database = "unavailable"
    return {
        "status": "ok",
        "redis": "ok",
        "database": database,
        "worker": "ok" if await live.worker_alive() else "not running",
    }


@router.get("/metrics", tags=["probes"], include_in_schema=False)
async def prometheus(request: Request, live: Live) -> Response:
    body = await metrics.render(live, request.app.state.config)
    return Response(body, media_type="text/plain; version=0.0.4; charset=utf-8")


@router.get("/api/v1/summary", tags=["status"])
async def summary(request: Request, live: Live) -> dict:
    nodes = await describe(request, live)
    return {
        "at": datetime.now(UTC),
        "worker_running": await live.worker_alive(),
        "pending_results": await live.pending(),
        "nodes": {s: sum(n["status"] == s for n in nodes) for s in Status.__args__},
        "incidents": await live.open_incidents(),
    }


@router.get("/api/v1/nodes", tags=["status"])
async def nodes(
    request: Request,
    live: Live,
    status: Status | None = None,
    kind: Kind | None = None,
    region: str | None = None,
) -> list[dict]:
    found = []
    for n in await describe(request, live):
        if (
            (status and n["status"] != status)
            or (kind and n["kind"] != kind)
            or (region and n["region"] != region)
        ):
            continue
        found.append(n | {"checks": {k: public_check(c) for k, c in n["checks"].items()}})
    return found


@router.get("/api/v1/nodes.geojson", tags=["map"])
async def nodes_geojson(
    request: Request,
    live: Live,
    status: Status | None = None,
    kind: Kind | None = None,
    region: str | None = None,
) -> Response:
    """Nodes as a GeoJSON FeatureCollection (RFC 7946), from live state."""
    features = [
        {
            "type": "Feature",
            "id": n["id"],
            "geometry": {"type": "Point", "coordinates": [n["lon"], n["lat"]]},
            "properties": {k: v for k, v in n.items() if k not in ("lon", "lat", "checks")},
        }
        for n in await nodes(request, live, status, kind, region)
    ]
    return JSONResponse(
        {"type": "FeatureCollection", "features": features}, media_type="application/geo+json"
    )


@router.get("/api/v1/nodes/{node_id}", tags=["status"])
async def node_detail(request: Request, live: Live, node: FoundNode) -> dict:
    """One node, including table bloat and index problems where they are checked."""
    found = next(n for n in await describe(request, live) if n["id"] == node.id)
    return found | {"checks": {k: public_check(c, detail=True) for k, c in found["checks"].items()}}


@router.get("/api/v1/nodes/{node_id}/checks/{check}/series", tags=["history"])
async def series(
    db: Db, node: FoundNode, check: str, hours: Annotated[int, Query(ge=1, le=24 * 90)] = 24
) -> list[dict]:
    if check not in {c.name for c in node.checks}:
        raise HTTPException(404, "no such check")
    return await db.series(node.id, check, hours)


@router.get("/api/v1/incidents", tags=["history"])
async def incidents(
    live: Live,
    db: Db,
    status: Literal["open", "all"] = "open",
    days: Annotated[int, Query(ge=1, le=365)] = 30,
    limit: Annotated[int, Query(ge=1, le=1000)] = 200,
) -> list[dict]:
    """Open incidents come from live state; ``status=all`` reads the history in PostGIS."""
    return await live.open_incidents() if status == "open" else await db.incidents(days, limit)


@router.get("/api/v1/sla", tags=["history"])
async def sla(
    request: Request, db: Db, days: Annotated[int, Query(ge=1, le=90)] = 30
) -> list[dict]:
    """Availability per node. Calculated at most once a minute, because it reads every result."""
    cache = request.app.state.sla_cache
    until, rows = cache.get(days, (0.0, []))
    if time.monotonic() >= until:
        rows = await db.sla(days, request.app.state.config.nodes)
        cache[days] = (time.monotonic() + 60, rows)
    return rows


@router.get("/tiles/nodes/{z}/{x}/{y}.mvt", tags=["map"], response_class=Response)
async def tile(
    db: Db,
    z: Annotated[int, Path(ge=0, le=22)],
    x: Annotated[int, Path(ge=0)],
    y: Annotated[int, Path(ge=0)],
) -> Response:
    """Mapbox Vector Tile with the layers ``nodes`` and ``links``."""
    if x >= 2**z or y >= 2**z:
        raise HTTPException(404, "tile is outside the grid")
    body = await db.tile(z, x, y)
    headers = {"Cache-Control": "public, max-age=15"}
    if not body:
        return Response(status_code=204, headers=headers)
    return Response(body, media_type="application/vnd.mapbox-vector-tile", headers=headers)


@router.post("/api/v1/nodes/{node_id}/heartbeat", tags=["edge"], status_code=204)
async def heartbeat(
    request: Request, live: Live, node_id: NodeId, beat: Heartbeat, token: Token
) -> None:
    """Called by an edge collector, with its own token (`gismon token <node>`)."""
    authorize(request, node_id, token)
    node = find_node(request, node_id)
    if not any(c.type == "heartbeat" for c in node.checks):
        raise HTTPException(409, "this node has no heartbeat check")
    await live.save_heartbeat(node_id, beat.model_dump(exclude_none=True))


@router.post("/api/v1/nodes/{node_id}/check", tags=["status"], status_code=202)
async def check_now(request: Request, live: Live, node_id: NodeId, token: Token) -> dict:
    """Run every check of a node now. Needs the admin token (`gismon token admin`)."""
    authorize(request, "admin", token)
    await live.redis.sadd(state.QUEUE, find_node(request, node_id).id)
    return {"queued": node_id}


@router.get("/", include_in_schema=False)
async def index() -> FileResponse:
    return FileResponse(str(STATIC / "index.html"))


async def observe(request: Request, call_next) -> Response:
    """Request id, size limit, one log line, metrics and security headers."""
    given = request.headers.get("x-request-id", "")
    request_id = given if REQUEST_ID.fullmatch(given) else uuid.uuid4().hex
    start = time.perf_counter()
    length = request.headers.get("content-length", "0")
    if request.method == "POST" and (not length.isdigit() or int(length) > MAX_REQUEST_BYTES):
        response: Response = JSONResponse({"detail": "request body too large"}, 413)
    elif "transfer-encoding" in request.headers:  # chunked: the size is not known in advance
        response = JSONResponse({"detail": "content-length required"}, 411)
    else:
        try:
            response = await call_next(request)
        except Exception:
            log.exception("unhandled error", extra={"request_id": request_id})
            response = JSONResponse({"detail": "internal error", "request_id": request_id}, 500)
    seconds = time.perf_counter() - start

    # The route pattern, not the path: paths would create a new metric series per tile.
    route = getattr(request.scope.get("route"), "path", "other")
    metrics.REQUESTS.labels(request.method, route, response.status_code).inc()
    metrics.REQUEST_SECONDS.labels(route).observe(seconds)
    log.log(
        logging.DEBUG if request.url.path in PROBE_PATHS else logging.INFO,
        "request",
        extra={
            "request_id": request_id,
            "method": request.method,
            "path": request.url.path,
            "status": response.status_code,
            "ms": round(seconds * 1000, 1),
            "client": request.client.host if request.client else None,
        },
    )
    response.headers["X-Request-ID"] = request_id
    for name, value in SECURITY_HEADERS.items():
        # The API docs page loads its scripts from a CDN, so this policy would break it.
        if not (name == "Content-Security-Policy" and request.url.path == "/docs"):
            response.headers.setdefault(name, value)
    return response


def create_app(
    settings: Settings, config: MonitorConfig, redis: Redis, history: History
) -> FastAPI:
    @asynccontextmanager
    async def lifespan(_: FastAPI):
        await history.open()
        log.info("api started", extra={"version": __version__, "nodes": len(config.nodes)})
        yield
        await history.close()
        await redis.aclose()

    app = FastAPI(title="Cloud GIS Monitor", version=__version__, lifespan=lifespan, redoc_url=None)
    app.state.settings, app.state.config = settings, config
    app.state.live, app.state.history = LiveState(redis), history
    app.state.sla_cache = {}

    @app.exception_handler(psycopg.Error)
    @app.exception_handler(PoolTimeout)
    async def database_down(request: Request, exc: Exception) -> JSONResponse:
        log.error("database error", extra={"path": request.url.path, "error": str(exc)[:300]})
        detail = "history is unavailable: the database cannot be reached"
        return JSONResponse({"detail": detail}, 503, {"Retry-After": "15"})

    @app.exception_handler(RedisError)
    async def redis_down(request: Request, exc: RedisError) -> JSONResponse:
        log.error("redis error", extra={"path": request.url.path, "error": str(exc)[:300]})
        detail = "live status is unavailable: Redis cannot be reached"
        return JSONResponse({"detail": detail}, 503, {"Retry-After": "15"})

    app.include_router(router)
    app.mount("/static", StaticFiles(directory=str(STATIC)), name="static")
    app.add_middleware(GZipMiddleware, minimum_size=1024)
    app.middleware("http")(observe)
    return app
