"""History in PostGIS: results, incidents, availability and vector tiles."""

from datetime import UTC, datetime, timedelta
from importlib.resources import files

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from .config import Node

SQL = files("gismon") / "sql"


class History:
    def __init__(self, dsn: str, size: int = 5):
        self.pool = AsyncConnectionPool(
            dsn,
            min_size=1,
            max_size=size,
            timeout=3,
            open=False,
            check=AsyncConnectionPool.check_connection,
            kwargs={
                "row_factory": dict_row,
                "connect_timeout": 3,
                "application_name": "gismon",
                "options": "-c statement_timeout=15000",
            },
        )

    async def open(self) -> None:
        # Do not wait: the monitor must start even when the database is down.
        await self.pool.open(wait=False)

    async def close(self) -> None:
        await self.pool.close(timeout=2)

    async def _all(self, query: str, params=None) -> list[dict]:
        async with self.pool.connection() as conn:
            return await (await conn.execute(query, params)).fetchall()

    async def ping(self) -> None:
        await self._all("SELECT 1 AS ok")

    async def migrate(self, nodes: list[Node]) -> None:
        async with self.pool.connection() as conn:
            await conn.execute("SELECT pg_advisory_xact_lock(hashtext('gismon.migrate'))")
            await conn.execute((SQL / "schema.sql").read_text())
            await conn.execute("UPDATE monitor.node SET active = false")
            for n in nodes:
                await conn.execute(
                    """INSERT INTO monitor.node (id, name, kind, region, upstream, geom)
                       VALUES (%s, %s, %s, %s, %s, ST_SetSRID(ST_MakePoint(%s, %s), 4326))
                       ON CONFLICT (id) DO UPDATE SET
                         name = excluded.name, kind = excluded.kind, region = excluded.region,
                         upstream = excluded.upstream, geom = excluded.geom, active = true""",
                    [n.id, n.name, n.kind, n.region, n.upstream, n.lon, n.lat],
                )

    async def write(self, events: list[dict], statuses: dict[str, str]) -> None:
        """Save a batch in one transaction. Writing the same batch twice changes nothing."""
        results = [e for e in events if e["kind"] == "result"]
        incidents = [e for e in events if e["kind"] == "incident"]
        days = {datetime.fromisoformat(e["at"]).astimezone(UTC).date() for e in results}
        async with self.pool.connection() as conn, conn.cursor() as cur:
            for day in sorted(days):
                await cur.execute("SELECT monitor.ensure_partition(%s)", [day])
            await cur.executemany(
                """INSERT INTO monitor.check_result
                     (at, id, node_id, check_name, status, latency_ms, message, data)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING""",
                [
                    (
                        *(e[k] for k in ("at", "id", "node_id", "check", "status", "latency_ms")),
                        e["message"],
                        Jsonb(e["data"]),
                    )
                    for e in results
                ],
            )
            await cur.executemany(
                """INSERT INTO monitor.incident
                     (id, node_id, check_name, severity, opened_at, closed_at, message)
                   VALUES (%s, %s, %s, %s, %s, %s, %s)
                   ON CONFLICT (id) DO UPDATE
                     SET closed_at = coalesce(excluded.closed_at, incident.closed_at)""",
                [
                    tuple(
                        e[k]
                        for k in (
                            *("id", "node_id", "check", "severity"),
                            *("opened_at", "closed_at", "message"),
                        )
                    )
                    for e in incidents
                ],
            )
            # Only changed rows, so that this table does not bloat either.
            await cur.executemany(
                "UPDATE monitor.node SET status = %s WHERE id = %s AND status <> %s",
                [(s, n, s) for n, s in statuses.items()],
            )

    async def drop_old(self, keep_days: int) -> int:
        rows = await self._all("SELECT monitor.drop_old_partitions(%s) AS n", [keep_days])
        return rows[0]["n"]

    async def series(self, node_id: str, check: str, hours: int) -> list[dict]:
        """Results over time, averaged into at most about 500 points."""
        return await self._all(
            """SELECT date_bin(make_interval(secs => greatest(60, %(h)s * 3600 / 500)),
                               at, 'epoch') AS at,
                      round(avg(latency_ms)::numeric, 1)::float AS latency_ms,
                      round(max(latency_ms)::numeric, 1)::float AS max_latency_ms,
                      count(*) AS samples,
                      count(*) FILTER (WHERE status = 'degraded') AS degraded,
                      count(*) FILTER (WHERE status = 'down') AS down
               FROM monitor.check_result
               WHERE node_id = %(node)s AND check_name = %(check)s
                 AND at > now() - make_interval(hours => %(h)s)
               GROUP BY 1 ORDER BY 1""",
            {"node": node_id, "check": check, "h": hours},
        )

    async def incidents(self, days: int, limit: int) -> list[dict]:
        return await self._all(
            """SELECT id::text, node_id, check_name AS "check", severity,
                      opened_at, closed_at, message
               FROM monitor.incident
               WHERE coalesce(closed_at, now()) > now() - make_interval(days => %s)
               ORDER BY opened_at DESC LIMIT %s""",
            [days, limit],
        )

    async def sla(self, days: int, nodes: list[Node]) -> list[dict]:
        """Availability per node: time outside critical incidents, overlaps counted once.

        Time that nobody observed counts as neither up nor down: before the first stored result,
        and while the monitor itself was off. ``coverage_pct`` says how much was observed.
        """
        return await self._all(
            (SQL / "sla.sql").read_text(),
            {
                "start": datetime.now(UTC) - timedelta(days=days),
                "nodes": [n.id for n in nodes],
                # Three missed rounds of the most frequent check, and at least five minutes.
                "gaps": [max(300, 3 * min(c.interval for c in n.checks)) for n in nodes],
            },
        )

    async def tile(self, z: int, x: int, y: int) -> bytes:
        rows = await self._all((SQL / "tile.sql").read_text(), {"z": z, "x": x, "y": y})
        return rows[0]["tile"]
