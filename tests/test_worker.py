"""The worker on a real Redis, including what happens while PostGIS is down."""

import asyncio
import json

import psycopg
import pytest
from psycopg_pool import PoolTimeout

from gismon import state
from gismon.outcome import Outcome
from gismon.worker import Worker


class FakeProber:
    def __init__(self, status="up"):
        self.status, self.calls = status, 0

    async def run(self, check, heartbeat=None):
        self.calls += 1
        return Outcome(self.status, "fake\0", 12.5, {"n": 1, "tables": [1, 2]})

    async def close(self):
        pass


@pytest.fixture
def worker_for(settings, config, redis):
    def make(history, status="up"):
        worker = Worker(settings, config, redis, history, FakeProber(status))
        worker.due = dict.fromkeys(worker.due, 0.0)
        return worker

    return make


async def one_round(worker):
    for key in worker.due:
        worker.due[key] = 0
    await worker.tick()
    await asyncio.gather(*worker.running.values())


async def test_results_reach_postgis(worker_for, history, redis):
    worker = worker_for(history)
    await one_round(worker)
    assert await redis.llen(state.PENDING) == 3
    await worker.flush()
    assert await redis.llen(state.PENDING) == 0
    rows = await history._all("SELECT node_id, message, data FROM monitor.check_result")
    assert len(rows) == 3
    # No NUL, which PostgreSQL cannot store, and no long lists in the history.
    assert all((r["message"], r["data"]) == ("fake", {"n": 1}) for r in rows)
    status = await history._all("SELECT DISTINCT status FROM monitor.node")
    assert status == [{"status": "up"}]


async def test_checks_go_on_while_postgis_is_down(worker_for, dead_history, history, redis):
    worker = worker_for(dead_history, status="down")
    for _ in range(3):
        await one_round(worker)
        with pytest.raises(PoolTimeout):
            await worker.flush()
    assert len(await worker.live.open_incidents()) == 3
    waiting = await redis.llen(state.PENDING)
    assert waiting == 9 + 3  # three results per round, and three incidents

    worker.history = history  # PostGIS is back
    await worker.flush()
    assert await redis.llen(state.PENDING) == 0
    rows = await history._all("SELECT count(*) AS n FROM monitor.check_result")
    assert rows[0]["n"] == 9
    assert len(await history.incidents(1, 10)) == 3


async def test_schema_is_rebuilt_after_the_database_was_replaced(worker_for, history, database):
    worker = worker_for(history)
    await one_round(worker)
    await worker.flush()
    with psycopg.connect(database, autocommit=True) as conn:
        conn.execute("DROP SCHEMA monitor CASCADE")
    await one_round(worker)
    with pytest.raises(psycopg.Error):
        await worker.flush()
    await worker.flush()
    rows = await history._all("SELECT count(*) AS n FROM monitor.check_result")
    assert rows[0]["n"] == 3


async def test_one_bad_event_does_not_block_the_rest(worker_for, history, redis):
    worker = worker_for(history)
    await one_round(worker)
    bad = json.loads(await redis.lindex(state.PENDING, 0)) | {"message": "a\0b"}
    await redis.lpush(state.PENDING, json.dumps(bad))
    await worker.flush()
    assert await redis.llen(state.PENDING) == 0
    rows = await history._all("SELECT count(*) AS n FROM monitor.check_result")
    assert rows[0]["n"] == 3


async def test_only_one_worker_runs_checks(worker_for, history, redis):
    first, second = worker_for(history), worker_for(history)
    await one_round(first)
    await one_round(second)
    assert (first.prober.calls, second.prober.calls) == (3, 0)
    await redis.delete(state.LEADER)  # the lease of a worker that died runs out
    await one_round(second)
    await one_round(first)
    assert (first.prober.calls, second.prober.calls) == (3, 3)


async def test_check_now(worker_for, history, redis):
    worker = worker_for(history)
    await one_round(worker)
    await redis.sadd(state.QUEUE, "db", "no-such-node")
    await worker.tick()
    await asyncio.gather(*worker.running.values())
    assert worker.prober.calls == 3 + 2


async def test_removed_checks_are_forgotten(worker_for, history, redis, config):
    worker = worker_for(history, status="down")
    await one_round(worker)
    await one_round(worker)
    assert len(await worker.live.open_incidents()) == 3
    await worker.flush()

    config.nodes = [n for n in config.nodes if n.id == "db"]
    await redis.delete(state.LEADER)
    later = worker_for(history)
    await one_round(later)
    assert {i["node_id"] for i in await later.live.open_incidents()} == {"db"}
    await later.flush()
    closed = {i["node_id"]: i["closed_at"] is not None for i in await history.incidents(1, 10)}
    assert closed == {"edge-1": True, "db": False}


async def test_run_survives_errors_and_stops_cleanly(worker_for, dead_history, redis):
    worker = worker_for(dead_history)
    task = asyncio.create_task(worker.run())
    await asyncio.sleep(1.5)
    assert worker.prober.calls >= 3
    assert await worker.live.worker_alive()
    worker.stopping.set()
    await asyncio.wait_for(task, 5)
    assert await redis.get(state.LEADER) is None
