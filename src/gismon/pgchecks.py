"""PostgreSQL and PostGIS checks. Read-only, and the login only needs the pg_monitor role."""

import os
import time
from contextlib import asynccontextmanager
from importlib.resources import files

import psycopg
from psycopg.rows import dict_row

from . import config
from .outcome import DEGRADED, DOWN, UP, Outcome

SQL = files("gismon") / "sql"


@asynccontextmanager
async def connect(check: config.DatabaseCheck):
    dsn = os.environ.get(check.dsn_env)
    if not dsn:
        raise ValueError(f"environment variable {check.dsn_env} is not set")
    conn = await psycopg.AsyncConnection.connect(
        dsn,
        autocommit=True,
        row_factory=dict_row,
        connect_timeout=max(2, int(check.timeout)),
        application_name="gismon-check",
        # Give up before the caller does, so that no query is left running on a busy server.
        options=f"-c statement_timeout={int(check.timeout * 900)} "
        "-c default_transaction_read_only=on",
    )
    async with conn:
        yield conn


async def connectivity(check: config.PostgresCheck) -> Outcome:
    start = time.perf_counter()
    async with connect(check) as conn:
        row = await (
            await conn.execute("""
            SELECT split_part(current_setting('server_version'), ' ', 1) AS version,
                   pg_is_in_recovery() AS replica,
                   pg_database_size(current_database()) AS database_bytes,
                   (SELECT count(*) FROM pg_stat_activity WHERE backend_type = 'client backend')
                     AS connections,
                   current_setting('max_connections')::int AS max_connections,
                   current_setting('archive_mode') <> 'off' AS archiving,
                   last_archived_time, last_failed_time, last_failed_wal,
                   EXISTS (SELECT FROM pg_extension WHERE extname = 'postgis') AS has_postgis
            FROM pg_stat_archiver""")
        ).fetchone()
        out = Outcome(UP, f"PostgreSQL {row['version']}")
        if row["has_postgis"]:
            # Reprojection also proves that PROJ and its data files work, not just the extension.
            spatial = await (
                await conn.execute("""
                SELECT postgis_lib_version() AS version,
                       round(ST_X(ST_Transform(ST_SetSRID(ST_MakePoint(10, 50), 4326), 3857))) AS x
                """)
            ).fetchone()
            out.data["postgis"] = spatial["version"]
            out.message += f", PostGIS {spatial['version']}"
            if int(spatial["x"]) != 1113195:
                out.worsen(DOWN, "PostGIS reprojection gives a wrong answer")
        elif check.require_postgis:
            out.worsen(DOWN, "PostGIS is not installed in this database")
    out.latency_ms = round((time.perf_counter() - start) * 1000, 1)

    used = 100 * row["connections"] / row["max_connections"]
    out.data |= {
        "version": row["version"],
        "replica": row["replica"],
        "database_bytes": row["database_bytes"],
        "connections": row["connections"],
        "connections_pct": round(used, 1),
    }
    if row["last_archived_time"]:
        out.data["wal_archived_at"] = row["last_archived_time"].isoformat()
    if used >= check.warn_connections_pct:
        out.worsen(DEGRADED, f"{used:.0f}% of connections in use")
    failed, archived = row["last_failed_time"], row["last_archived_time"]
    if row["archiving"] and failed and (archived is None or failed > archived):
        out.worsen(DEGRADED, f"WAL archiving is failing ({row['last_failed_wal']})")
    if out.latency_ms > check.warn_ms:
        out.worsen(DEGRADED, f"slow: {out.latency_ms:.0f} ms")
    return out


async def tables(check: config.TablesCheck) -> Outcome:
    min_bytes = int(check.min_table_mb * 1024**2)
    async with connect(check) as conn:
        found = await (
            await conn.execute("SELECT to_regproc('pgstattuple_approx') IS NOT NULL AS ok")
        ).fetchone()
        bloat_sql = (SQL / "tables.sql").read_text()
        rows = await (await conn.execute(bloat_sql)).fetchall()
        if found["ok"]:
            for t in [t for t in rows if t["bytes"] >= min_bytes][:20]:
                exact = await (
                    await conn.execute(
                        "SELECT approx_free_percent + dead_tuple_percent AS pct "
                        "FROM pgstattuple_approx(%s::oid::regclass)",
                        [t["oid"]],
                    )
                ).fetchone()
                t["bloat_pct"] = round(exact["pct"], 1)
        indexes = await (await conn.execute((SQL / "indexes.sql").read_text())).fetchall()

    out = Outcome(UP)
    for t in rows:
        del t["oid"]
        big = t["bytes"] >= min_bytes
        wasted = t["bloat_pct"] if t["bloat_pct"] is not None else t["dead_pct"]
        t["bloated"] = big and wasted >= check.warn_bloat_pct
    bloated = [t["table"] for t in rows if t["bloated"]]
    invalid = [i["index"] for i in indexes if i["problem"] == "invalid"]
    missing = [
        i["table"]
        for i in indexes
        if i["problem"] == "no_spatial_index" and i["bytes"] >= min_bytes
    ]
    unused = [i for i in indexes if i["problem"] == "unused"]
    if bloated:
        out.worsen(DEGRADED, f"bloated: {', '.join(bloated[:3])}")
    if invalid:
        out.worsen(DEGRADED, f"invalid index: {', '.join(invalid[:3])}")
    if missing:
        out.worsen(DEGRADED, f"no spatial index: {', '.join(missing[:3])}")
    out.message = out.message or f"{len(rows)} tables checked"
    out.data = {
        "bloated_tables": len(bloated),
        "invalid_indexes": len(invalid),
        "unused_indexes": len(unused),
        "unused_index_bytes": sum(i["bytes"] for i in unused),
        # Kept in Redis for the API, but not in the history table. See store.py.
        "tables": rows,
        "index_problems": indexes,
    }
    return out
