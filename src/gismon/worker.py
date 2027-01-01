"""Runs the checks on schedule and moves results from Redis to PostGIS."""

import asyncio
import json
import logging
import random
import signal
import time
import uuid
from datetime import UTC, date, datetime

import psycopg
from psycopg_pool import PoolTimeout
from redis.asyncio import Redis
from redis.exceptions import RedisError

from . import state
from .config import Check, MonitorConfig, Settings
from .outcome import worst
from .probes import Prober
from .state import LiveState
from .store import History

log = logging.getLogger("gismon.worker")

LEASE_SECONDS = 20
MAX_PARALLEL = 20
BATCH = 500

# Extends the lease only if this worker still holds it.
RENEW = """
if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('expire', KEYS[1], ARGV[2])
else return 0 end"""
RELEASE = """
if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) else return 0 end"""


class Worker:
    def __init__(
        self,
        settings: Settings,
        config: MonitorConfig,
        redis: Redis,
        history: History,
        prober: Prober | None = None,
    ):
        self.settings, self.config = settings, config
        self.redis, self.live, self.history = redis, LiveState(redis), history
        self.prober = prober or Prober()
        self.id = uuid.uuid4().hex
        self.stopping = asyncio.Event()
        self.leading = False
        self.slots = asyncio.Semaphore(MAX_PARALLEL)
        self.running: dict[tuple[str, str], asyncio.Task] = {}
        # Spread the first round over a few seconds, so a restart is not a burst.
        self.due = {
            (n.id, c.name): time.monotonic() + random.uniform(0, min(5, c.interval))  # noqa: S311
            for n in config.nodes
            for c in n.checks
        }
        self._migrated = False
        self._cleaned: date | None = None

    async def run(self) -> None:
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, self.stopping.set)
        await self.history.open()
        log.info("worker started", extra={"worker": self.id, "checks": len(self.due)})
        try:
            await asyncio.gather(
                self._every(1, self.tick, "schedule"), self._every(3, self.flush, "history")
            )
        finally:
            for task in self.running.values():
                task.cancel()
            await asyncio.gather(*self.running.values(), return_exceptions=True)
            try:
                await self.redis.eval(RELEASE, 1, state.LEADER, self.id)
            except RedisError:
                log.warning("could not release the lease; it expires by itself")
            await self.prober.close()
            await self.history.close()
            log.info("worker stopped")

    async def _every(self, seconds: float, step, name: str) -> None:
        """Repeat until stopped. An outage is logged when it starts and ends, not every round."""
        failing = False
        while not self.stopping.is_set():
            try:
                await step()
                if failing:
                    log.info("%s recovered", name)
                failing = False
            except (RedisError, psycopg.Error, PoolTimeout, OSError) as e:
                if not failing:
                    log.error("%s unavailable, will retry", name, extra={"error": str(e)[:300]})
                failing = True
            except Exception:
                log.exception("unexpected error in %s", name)
                failing = True
            try:
                await asyncio.wait_for(self.stopping.wait(), seconds)
            except TimeoutError:
                continue

    async def _lead(self) -> bool:
        """Only one worker runs checks. A second one takes over when the lease expires."""
        held = await self.redis.eval(RENEW, 1, state.LEADER, self.id, LEASE_SECONDS)
        if not held:
            held = await self.redis.set(state.LEADER, self.id, nx=True, ex=LEASE_SECONDS)
        if held and not self.leading:
            await self.live.forget_removed(self.config, datetime.now(UTC))
            log.info("this worker now runs the checks", extra={"worker": self.id})
        elif self.leading and not held:
            log.warning("another worker took over", extra={"worker": self.id})
        self.leading = bool(held)
        return self.leading

    async def tick(self) -> None:
        if not await self._lead():
            return
        await self.redis.set(state.WORKER, self.id, ex=LEASE_SECONDS)
        for node_id in await self.redis.spop(state.QUEUE, 50) or []:
            for key in self.due:
                if key[0] == node_id:
                    self.due[key] = 0
        now = time.monotonic()
        for node in self.config.nodes:
            for check in node.checks:
                key = (node.id, check.name)
                if self.due[key] <= now and key not in self.running:
                    self.due[key] = now + check.interval
                    task = asyncio.create_task(self.check(node.id, check))
                    self.running[key] = task
                    task.add_done_callback(lambda _, k=key: self.running.pop(k, None))

    async def check(self, node_id: str, check: Check) -> None:
        async with self.slots:
            try:
                beat = await self.live.heartbeat(node_id) if check.type == "heartbeat" else None
                started = datetime.now(UTC)
                outcome = await self.prober.run(check, beat)
                changed = await self.live.record(node_id, check, outcome, started)
            except RedisError as e:
                log.error("result lost: Redis unavailable", extra={"error": str(e)[:300]})
                return
        for i in changed:
            log.warning(
                "incident %s",
                "closed" if i["closed_at"] else "opened",
                extra={k: i[k] for k in ("id", "node_id", "check", "severity")}
                | {"reason": i["message"]},
            )

    async def _write(self, events: list[dict], statuses: dict[str, str]) -> None:
        """Save a batch. One unusable event must not block every later one."""
        try:
            await self.history.write(events, statuses)
        except psycopg.DataError as e:
            if len(events) == 1:
                log.error("event dropped", extra={"event": events[0], "error": str(e)[:300]})
                return
            for event in events:
                await self._write([event], statuses)

    async def flush(self) -> None:
        """Write waiting results to PostGIS. They leave Redis only after the commit."""
        if not self.leading:
            self._migrated = False
            return
        try:
            if not self._migrated:
                await self.history.migrate(self.config.nodes)
                self._migrated = True
            while raw := await self.redis.lrange(state.PENDING, 0, BATCH - 1):
                checks = await self.live.checks()
                statuses = {n: worst(c["status"] for c in cs.values()) for n, cs in checks.items()}
                await self._write([json.loads(r) for r in raw], statuses)
                # Remove by value from the head: the list may have been trimmed meanwhile.
                async with self.redis.pipeline(transaction=True) as pipe:
                    for item in raw:
                        pipe.lrem(state.PENDING, 1, item)
                    await pipe.execute()
            today = datetime.now(UTC).date()
            if self._cleaned != today:
                dropped = await self.history.drop_old(self.settings.retention_days)
                self._cleaned = today
                log.info("old results removed", extra={"partitions": dropped})
        except psycopg.Error:
            # The database may have been restored or replaced, so check the schema again.
            self._migrated = False
            raise
