from pathlib import Path

import pytest
from pydantic import ValidationError

from gismon.config import MonitorConfig, Settings, load

ROOT = Path(__file__).parents[1]


def node(**changes) -> dict:
    base = {"id": "a", "name": "A", "kind": "server", "region": "r", "lon": 0, "lat": 0}
    return base | {"checks": [{"type": "disk", "path": "/"}]} | changes


def test_shipped_configuration_is_valid():
    config = load(ROOT / "config/monitor.yml")
    assert len(config.nodes) == 9
    assert all(c.interval and c.timeout for n in config.nodes for c in n.checks)


def test_defaults_are_filled_in_but_do_not_override():
    checks = [
        {"type": "disk", "path": "/"},
        {"type": "disk", "name": "b", "path": "/", "interval": 9},
    ]
    config = MonitorConfig.model_validate(
        {"defaults": {"interval": 30}, "nodes": [node(checks=checks)]}
    )
    first, second = config.nodes[0].checks
    assert (first.name, first.interval, first.fail_after) == ("disk", 30, 3)
    assert second.interval == 9


@pytest.mark.parametrize(
    ("nodes", "message"),
    [
        ([node(), node()], "duplicate node ids"),
        ([node(upstream="missing")], "is not another node"),
        ([node(upstream="a")], "is not another node"),
        ([node(lat=91)], "less than or equal to 90"),
        ([node(id="Bad Id")], "should match pattern"),
        ([node(checks=[{"type": "disk", "path": "/"}] * 2)], "share a name"),
        ([node(checks=[{"type": "disk", "path": "/", "warn_pc": 1}])], "Extra inputs"),
        ([node(checks=[{"type": "ping"}])], "does not match any of the expected tags"),
        ([node(checks=[{"type": "http", "url": "file:///etc/passwd"}])], "URL scheme"),
        ([], "at least 1 item"),
    ],
)
def test_mistakes_are_refused(nodes, message):
    with pytest.raises(ValidationError, match=message):
        MonitorConfig.model_validate({"nodes": nodes})


def test_tokens_belong_to_one_subject(settings):
    token = settings.token("edge-1")
    assert settings.token_ok("edge-1", token)
    assert not settings.token_ok("edge-2", token)
    assert not settings.token_ok("admin", token)
    assert not settings.token_ok("edge-1", "é")
    other = Settings(database_url="postgresql://x", secret_key="t" * 32)
    assert not other.token_ok("edge-1", token)


def test_secrets_are_not_shown(settings):
    assert "s" * 32 not in repr(settings)
