"""When incidents open, change severity and close."""

from datetime import UTC, datetime, timedelta

import pytest
from pydantic import TypeAdapter

from gismon.config import AnyCheck
from gismon.outcome import Outcome
from gismon.state import advance

T0 = datetime(2027, 1, 1, tzinfo=UTC)
CHECK = TypeAdapter(AnyCheck).validate_python(
    {"type": "http", "name": "web", "url": "http://x.test", "fail_after": 3, "recover_after": 2}
)
WORDS = {"u": "up", "g": "degraded", "d": "down", "?": "unknown"}


def play(results: str) -> list[tuple]:
    """Feed one result a minute. Returns (severity, opened minute, closed minute or None)."""
    state, incidents = None, {}
    for minute, letter in enumerate(results):
        now = T0 + timedelta(minutes=minute)
        state, changed = advance(state, Outcome(WORDS[letter]), CHECK, "n", now)
        incidents |= {i["id"]: i for i in changed}

    def minute_of(iso):
        return iso and int((datetime.fromisoformat(iso) - T0).total_seconds() / 60)

    return [
        (i["severity"], minute_of(i["opened_at"]), minute_of(i["closed_at"]))
        for i in incidents.values()
    ]


@pytest.mark.parametrize(
    ("results", "expected"),
    [
        ("uuuu", []),
        # Two bad results are not enough, however often that happens.
        ("udduddudd", []),
        # The outage is measured from its first bad result to its first good one.
        ("uudddduu", [("critical", 2, 6)]),
        ("dddu", [("critical", 0, None)]),
        ("ddduduu", [("critical", 0, 5)]),
        ("ggg", [("warning", 0, None)]),
        # Mixed bad results confirm the milder level first.
        ("dgd", [("warning", 0, None)]),
        # A warning that turns critical becomes two incidents, so that the degraded hours do
        # not count as downtime.
        ("gggddduu", [("warning", 0, 3), ("critical", 3, 6)]),
        ("dddgg", [("critical", 0, 3), ("warning", 3, None)]),
        ("dddgu", [("critical", 0, 3), ("warning", 3, None)]),
        ("dddguuu", [("critical", 0, 3), ("warning", 3, 5)]),
        # "unknown" is no evidence either way.
        ("dd?d", [("critical", 0, None)]),
        ("???", []),
    ],
)
def test_incidents(results, expected):
    assert play(results) == expected


def test_since_is_the_start_of_the_confirmed_state():
    state = None
    for minute, letter in enumerate("uuddd"):
        now = T0 + timedelta(minutes=minute)
        state, _ = advance(state, Outcome(WORDS[letter]), CHECK, "n", now)
    assert state["since"] == (T0 + timedelta(minutes=2)).isoformat()
    assert state["level"] == "down"
