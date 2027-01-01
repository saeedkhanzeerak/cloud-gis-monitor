"""Prometheus metrics, built from the live state on every scrape."""

from datetime import datetime

from prometheus_client import CollectorRegistry, Counter, Histogram, generate_latest
from prometheus_client.core import GaugeMetricFamily

from .config import MonitorConfig
from .outcome import SEVERITY
from .state import LiveState

# Requests to this API itself. Everything else is computed in `render`.
API = CollectorRegistry()
REQUESTS = Counter(
    "gismon_http_requests", "API requests", ["method", "route", "status"], registry=API
)
REQUEST_SECONDS = Histogram(
    "gismon_http_request_duration_seconds", "API request time", ["route"], registry=API
)

# Values copied from a check's data: field -> (metric, help, is a timestamp)
FIELDS = {
    "tls_expires_at": ("gismon_tls_expiry_timestamp_seconds", "Certificate expiry", True),
    "used_pct": ("gismon_disk_used_percent", "Disk space used", False),
    "disk_pct": ("gismon_edge_disk_used_percent", "Disk space used on an edge collector", False),
    "queue_depth": ("gismon_edge_queue_depth", "Records waiting on an edge collector", False),
    "connections_pct": ("gismon_pg_connections_percent", "Connections in use", False),
    "database_bytes": ("gismon_pg_database_bytes", "Database size", False),
    "wal_archived_at": ("gismon_pg_wal_archived_timestamp_seconds", "Last archived WAL", True),
    "bloated_tables": ("gismon_pg_bloated_tables", "Tables over the bloat limit", False),
    "invalid_indexes": ("gismon_pg_invalid_indexes", "Invalid indexes", False),
    "unused_index_bytes": ("gismon_pg_unused_index_bytes", "Size of unused indexes", False),
    "last_backup_at": ("gismon_backup_last_success_timestamp_seconds", "Last good dump", True),
    "backup_seconds": ("gismon_backup_duration_seconds", "Time the last dump took", False),
    "backup_bytes": ("gismon_backup_size_bytes", "Size of the last dump", False),
    "last_base_backup_at": (
        "gismon_base_backup_last_success_timestamp_seconds",
        "Last good base backup",
        True,
    ),
    "restore_tested_at": ("gismon_restore_test_timestamp_seconds", "Last restore test", True),
}


class _Live:
    def __init__(self, families):
        self.families = families

    def collect(self):
        yield from self.families


async def render(live: LiveState, config: MonitorConfig) -> bytes:
    labels = ["node", "region", "check"]
    up = GaugeMetricFamily("gismon_check_up", "1 when the last check was up", labels=labels)
    status = GaugeMetricFamily(
        "gismon_check_status", "0 up, 1 unknown, 2 degraded, 3 down", labels=labels
    )
    latency = GaugeMetricFamily("gismon_check_latency_seconds", "Response time", labels=labels)
    last = GaugeMetricFamily("gismon_check_timestamp_seconds", "Time of the check", labels=labels)
    extra = {m: GaugeMetricFamily(m, h, labels=labels) for m, h, _ in FIELDS.values()}
    bloat = GaugeMetricFamily(
        "gismon_pg_table_bloat_percent", "Dead and free space", labels=["node", "table"]
    )
    incidents = GaugeMetricFamily(
        "gismon_open_incidents", "Incidents open now", labels=["node", "check", "severity"]
    )

    states = await live.checks()
    for node in config.nodes:
        for name, s in states.get(node.id, {}).items():
            key = [node.id, node.region, name]
            up.add_metric(key, s["status"] == "up")
            status.add_metric(key, SEVERITY[s["status"]])
            last.add_metric(key, datetime.fromisoformat(s["at"]).timestamp())
            if s["latency_ms"] is not None:
                latency.add_metric(key, s["latency_ms"] / 1000)
            for field, (metric, _, is_time) in FIELDS.items():
                if (value := s["data"].get(field)) is not None:
                    number = datetime.fromisoformat(value).timestamp() if is_time else value
                    extra[metric].add_metric(key, number)
            for t in s["data"].get("tables", []):
                pct = t["bloat_pct"] if t["bloat_pct"] is not None else t["dead_pct"]
                bloat.add_metric([node.id, t["table"]], pct)
    for i in await live.open_incidents():
        incidents.add_metric([i["node_id"], i["check"], i["severity"]], 1)

    worker = GaugeMetricFamily(
        "gismon_worker_up", "1 while a worker runs checks", value=int(await live.worker_alive())
    )
    pending = GaugeMetricFamily(
        "gismon_pending_results", "Results not yet in PostGIS", value=await live.pending()
    )
    registry = CollectorRegistry()
    registry.register(
        _Live([up, status, latency, last, *extra.values(), bloat, incidents, worker, pending])
    )
    return generate_latest(registry) + generate_latest(API)
