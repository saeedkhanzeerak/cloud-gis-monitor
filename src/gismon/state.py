"""Live state in Redis, and the rule that turns check results into incidents.

Live state is kept out of PostGIS on purpose. PostGIS is one of the things being watched, so the
map, the metrics and the incident list have to keep working while it is down. Results wait in a
Redis list and are written to PostGIS once it is back.
"""

import json
import uuid
from datetime import UTC, datetime
from typing import Any

from redis.asyncio import Redis

from .config import Check, MonitorConfig
from .outcome import DEGRADED, DOWN, UNKNOWN, UP, Outcome

PREFIX = "gismon:"
STATE, INCIDENTS, PENDING = PREFIX + "state", PREFIX + "incidents", PREFIX + "pending"
HEARTBEATS, QUEUE = PREFIX + "heartbeats", PREFIX + "queue"
LEADER, WORKER = PREFIX + "leader", PREFIX + "worker"

# About three days of results for 50 checks a minute, in roughly 100 MB. The oldest go first.
MAX_PENDING = 200_000
LEVELS = (UP, DEGRADED, DOWN)
SEVERITY_NAME = {DEGRADED: "warning", DOWN: "critical"}


def advance(
    prev: dict | None, outcome: Outcome, check: Check, node_id: str, now: datetime
) -> tuple[dict, list[dict]]:
    """Next state of a check, plus any incidents that opened or closed.

    The confirmed level changes only after several results in a row on the same side of it:
    ``fail_after`` to get worse, ``recover_after`` to get better. It then moves to the level
    closest to the old one in that run, so down-degraded-down confirms "degraded" first.
    Times are those of the first result in the run, so outage lengths are not cut short.
    """
    at = now.isoformat()
    state = {
        "status": outcome.status,
        "at": at,
        "latency_ms": outcome.latency_ms,
        "message": outcome.message,
        "data": outcome.data,
        "level": (prev or {}).get("level", UP),
        "since": (prev or {}).get("since", at),
        "run": None,
        "incident": (prev or {}).get("incident"),
    }
    run = (prev or {}).get("run")
    if outcome.status == UNKNOWN:  # no evidence either way, so a run is neither ended nor longer
        return state | {"run": run}, []
    if outcome.status == state["level"]:
        return state, []

    confirmed, level = LEVELS.index(state["level"]), LEVELS.index(outcome.status)
    worse = level > confirmed
    if run and run["worse"] == worse:
        closest = (min if worse else max)(run["target"], level)
        run = {**run, "count": run["count"] + 1, "target": closest}
    else:
        run = {"worse": worse, "count": 1, "since": at, "target": level}
    if run["count"] < (check.fail_after if worse else check.recover_after):
        return state | {"run": run}, []

    changed = []
    if state["incident"]:
        changed.append({**state["incident"], "closed_at": run["since"]})
    new_level = LEVELS[run["target"]]
    incident = None
    if new_level != UP:
        incident = {
            "id": str(uuid.uuid4()),
            "node_id": node_id,
            "check": check.name,
            "severity": SEVERITY_NAME[new_level],
            "opened_at": run["since"],
            "closed_at": None,
            "message": outcome.message,
        }
        changed.append(incident)
    return state | {"level": new_level, "since": run["since"], "incident": incident}, changed


class LiveState:
    def __init__(self, redis: Redis):
        self.redis = redis

    async def record(self, node_id: str, check: Check, outcome: Outcome, now: datetime) -> list:
        """Save one result. Returns the incidents that opened or closed."""
        # PostgreSQL text cannot hold NUL, and messages quote what a remote server sent.
        outcome.message = outcome.message.replace("\0", "")
        key = f"{node_id}/{check.name}"
        raw = await self.redis.hget(STATE, key)
        state, changed = advance(json.loads(raw) if raw else None, outcome, check, node_id, now)
        result = {
            "kind": "result",
            "id": str(uuid.uuid4()),
            "at": now.isoformat(),
            "node_id": node_id,
            "check": check.name,
            "status": outcome.status,
            "latency_ms": outcome.latency_ms,
            "message": outcome.message,
            # Table-by-table lists are for the live view; storing them each time would be huge.
            "data": {k: v for k, v in outcome.data.items() if not isinstance(v, list)},
        }
        events = [result, *({"kind": "incident", **i} for i in changed)]
        async with self.redis.pipeline(transaction=True) as pipe:
            pipe.hset(STATE, key, json.dumps(state))
            self._save_incidents(pipe, changed)
            pipe.rpush(PENDING, *map(json.dumps, events))
            pipe.ltrim(PENDING, -MAX_PENDING, -1)
            await pipe.execute()
        return changed

    @staticmethod
    def _save_incidents(pipe, changed: list[dict]) -> None:
        for incident in changed:
            if incident["closed_at"]:
                pipe.hdel(INCIDENTS, incident["id"])
            else:
                pipe.hset(INCIDENTS, incident["id"], json.dumps(incident))

    async def forget_removed(self, config: MonitorConfig, now: datetime) -> None:
        """Drop checks that are no longer configured, and close their incidents."""
        known = {f"{n.id}/{c.name}" for n in config.nodes for c in n.checks}
        async with self.redis.pipeline(transaction=True) as pipe:
            for key, raw in (await self.redis.hgetall(STATE)).items():
                if key in known:
                    continue
                pipe.hdel(STATE, key)
                if incident := json.loads(raw)["incident"]:
                    closed = {**incident, "closed_at": now.isoformat()}
                    self._save_incidents(pipe, [closed])
                    pipe.rpush(PENDING, json.dumps({"kind": "incident", **closed}))
            await pipe.execute()

    async def checks(self) -> dict[str, dict[str, dict]]:
        """Latest state of every check, as {node: {check: state}}."""
        found: dict[str, dict[str, dict]] = {}
        for key, raw in (await self.redis.hgetall(STATE)).items():
            node_id, name = key.split("/", 1)
            found.setdefault(node_id, {})[name] = json.loads(raw)
        return found

    async def open_incidents(self) -> list[dict]:
        found = map(json.loads, (await self.redis.hgetall(INCIDENTS)).values())
        return sorted(found, key=lambda i: i["opened_at"], reverse=True)

    async def heartbeat(self, node_id: str) -> dict | None:
        raw = await self.redis.hget(HEARTBEATS, node_id)
        return json.loads(raw) if raw else None

    async def save_heartbeat(self, node_id: str, beat: dict[str, Any]) -> None:
        beat["received_at"] = datetime.now(UTC).timestamp()
        await self.redis.hset(HEARTBEATS, node_id, json.dumps(beat))

    async def worker_alive(self) -> bool:
        return bool(await self.redis.exists(WORKER))

    async def pending(self) -> int:
        return await self.redis.llen(PENDING)
