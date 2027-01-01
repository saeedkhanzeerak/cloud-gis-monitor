"""Settings from the environment, and the list of monitored nodes from a YAML file."""

import hashlib
import hmac
from pathlib import Path
from typing import Annotated, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, HttpUrl, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

Slug = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9-]{0,62}$")]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="GISMON_")

    database_url: SecretStr
    redis_url: SecretStr = SecretStr("redis://localhost:6379/0")
    config_file: Path = Path("config/monitor.yml")
    # Signs one token per edge collector, and authorises "check now" requests.
    secret_key: SecretStr = Field(min_length=32)
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    retention_days: int = Field(default=45, ge=2)

    def token(self, subject: str) -> str:
        """Token for an edge node, or for ``admin``. One leaked token exposes one subject."""
        key = self.secret_key.get_secret_value().encode()
        return hmac.new(key, subject.encode(), hashlib.sha256).hexdigest()

    def token_ok(self, subject: str, given: str) -> bool:
        return hmac.compare_digest(self.token(subject).encode(), given.encode())


class Check(BaseModel):
    """Fields every check shares. ``None`` means "use the file's defaults"."""

    model_config = ConfigDict(extra="forbid")

    name: Slug | None = None
    interval: int | None = Field(default=None, ge=5, description="seconds between checks")
    timeout: float | None = Field(default=None, gt=0, le=120)
    fail_after: int | None = Field(default=None, ge=1, description="bad results before an incident")
    recover_after: int | None = Field(default=None, ge=1, description="good results to close it")


class DatabaseCheck(Check):
    dsn_env: str = "GISMON_DATABASE_URL"


class PostgresCheck(DatabaseCheck):
    """Connectivity, PostGIS, connection use and WAL archiving."""

    type: Literal["postgres"]
    warn_ms: float = 500
    warn_connections_pct: float = 80
    require_postgis: bool = True


class TablesCheck(DatabaseCheck):
    """Table bloat and index health."""

    type: Literal["tables"]
    min_table_mb: float = Field(
        default=10, ge=0, description="smaller tables never raise a warning"
    )
    warn_bloat_pct: float = 40


class DiskCheck(Check):
    type: Literal["disk"]
    path: Path
    warn_pct: float = 80
    critical_pct: float = 90


class BackupCheck(Check):
    """Reads the manifests written by scripts/backup.sh."""

    type: Literal["backup"]
    path: Path
    database: str
    max_age_hours: float = 26
    max_base_age_days: float | None = 8
    min_size_ratio: float = Field(default=0.5, description="warn when a dump shrinks below this")


class HeartbeatCheck(Check):
    """An edge collector that reports in, because nothing can connect to it."""

    type: Literal["heartbeat"]
    max_age: int = Field(default=180, ge=10, description="seconds of silence before it is down")
    warn_disk_pct: float = 85
    warn_queue: int = 1000


class WebCheck(Check):
    url: HttpUrl
    warn_ms: float = 2000
    tls_warn_days: int = 21
    tls_critical_days: int = 7


class HttpCheck(WebCheck):
    type: Literal["http"]
    expect_status: list[int] = [200]
    expect_text: str | None = None


class OgcCheck(WebCheck):
    type: Literal["ogc"]
    service: Literal["WMS", "WFS", "WMTS", "WCS", "features"]


class ArcGISCheck(WebCheck):
    type: Literal["arcgis"]
    token_env: str | None = None


class TileCheck(WebCheck):
    type: Literal["tile"]
    allow_empty: bool = False


AnyCheck = Annotated[
    PostgresCheck
    | TablesCheck
    | DiskCheck
    | BackupCheck
    | HeartbeatCheck
    | HttpCheck
    | OgcCheck
    | ArcGISCheck
    | TileCheck,
    Field(discriminator="type"),
]


class Node(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: Slug
    name: str
    kind: Literal["server", "edge", "service"]
    region: str
    lon: float = Field(ge=-180, le=180)
    lat: float = Field(ge=-90, le=90)
    upstream: Slug | None = Field(default=None, description="node this one sends its data to")
    checks: list[AnyCheck] = Field(min_length=1)


class Defaults(BaseModel):
    model_config = ConfigDict(extra="forbid")

    interval: int = Field(default=60, ge=5)
    timeout: float = Field(default=10, gt=0, le=120)
    fail_after: int = Field(default=3, ge=1)
    recover_after: int = Field(default=2, ge=1)


class MonitorConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    defaults: Defaults = Defaults()
    nodes: list[Node] = Field(min_length=1)

    @model_validator(mode="after")
    def _resolve(self) -> "MonitorConfig":
        ids = [n.id for n in self.nodes]
        if dupes := {i for i in ids if ids.count(i) > 1}:
            raise ValueError(f"duplicate node ids: {sorted(dupes)}")
        for node in self.nodes:
            if node.upstream == node.id or (node.upstream and node.upstream not in ids):
                raise ValueError(f"{node.id}: upstream '{node.upstream}' is not another node")
            for check in node.checks:
                check.name = check.name or check.type
                for field in Defaults.model_fields:
                    if getattr(check, field) is None:
                        setattr(check, field, getattr(self.defaults, field))
            names = [c.name for c in node.checks]
            if len(set(names)) < len(names):
                raise ValueError(f"{node.id}: two checks share a name; set 'name' on one of them")
        return self

    def node(self, node_id: str) -> Node | None:
        return next((n for n in self.nodes if n.id == node_id), None)


def load(path: Path) -> MonitorConfig:
    return MonitorConfig.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")) or {})
