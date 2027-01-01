"""One function per check type. Each returns an Outcome and never raises for a failing target."""

import asyncio
import json
import os
import re
import shutil
import ssl
import time
from datetime import UTC, datetime

import httpx
from cryptography import x509

from . import __version__, config, pgchecks
from .outcome import DEGRADED, DOWN, UNKNOWN, UP, Outcome

MAX_BODY = 2 * 1024 * 1024
TLS_CACHE_SECONDS = 3600
HEADERS = {"User-Agent": f"cloud-gis-monitor/{__version__}"}


class BadReply(Exception):
    """The server answered, but not with a working service."""


class Prober:
    """Runs checks. Holds the HTTP client and a short-lived certificate cache."""

    def __init__(self, client: httpx.AsyncClient | None = None):
        self.client = client or httpx.AsyncClient(
            headers=HEADERS, follow_redirects=True, max_redirects=3
        )
        self._tls: dict[tuple[str, int], tuple[float, datetime]] = {}

    async def close(self) -> None:
        await self.client.aclose()

    async def run(self, check: config.Check, heartbeat: dict | None = None) -> Outcome:
        try:
            async with asyncio.timeout(check.timeout):
                match check:
                    case config.PostgresCheck():
                        return await pgchecks.connectivity(check)
                    case config.TablesCheck():
                        return await pgchecks.tables(check)
                    case config.DiskCheck():
                        return disk(check)
                    case config.BackupCheck():
                        return await asyncio.to_thread(backup, check)
                    case config.HeartbeatCheck():
                        return heartbeat_age(check, heartbeat)
                    case config.WebCheck():
                        return await self.web(check)
        except TimeoutError:
            return Outcome(DOWN, f"no answer within {check.timeout:g} s")
        except Exception as e:
            # A probe must never stop the worker; the reason is shown on the node.
            return Outcome(DOWN, reason(e))
        raise TypeError(f"no probe for {type(check).__name__}")

    async def web(self, check: config.WebCheck) -> Outcome:
        url, headers = request_for(check)
        out = Outcome(UP)
        start = time.perf_counter()
        try:
            async with self.client.stream("GET", url, headers=headers, timeout=check.timeout) as r:
                body, complete = await read_up_to(r, MAX_BODY)
                out.latency_ms = round((time.perf_counter() - start) * 1000, 1)
                out.data["http_status"] = r.status_code
                out.message = verify(check, r, body, complete)
        except BadReply as e:
            out.worsen(DOWN, str(e))
        except httpx.HTTPError as e:
            out.worsen(DOWN, reason(e))

        if out.latency_ms is not None and out.latency_ms > check.warn_ms:
            out.worsen(DEGRADED, f"slow: {out.latency_ms:.0f} ms (limit {check.warn_ms:.0f})")
        if url.scheme == "https":
            await self.certificate(check, url, out)
        return out

    async def certificate(self, check: config.WebCheck, url: httpx.URL, out: Outcome) -> None:
        """Certificate expiry, read separately so that it is known even once it has expired."""
        key = (url.host, url.port or 443)
        seen, expires = self._tls.get(key, (0.0, None))
        if expires is None or time.monotonic() - seen > TLS_CACHE_SECONDS or out.status == DOWN:
            try:
                expires = await certificate_expiry(*key)
            except (OSError, ssl.SSLError, ValueError) as e:
                out.data["tls_error"] = reason(e)
                return
            self._tls[key] = (time.monotonic(), expires)
        days = (expires - datetime.now(UTC)).total_seconds() / 86400
        out.data |= {"tls_expires_at": expires.isoformat(), "tls_days": round(days, 1)}
        if days < 0:
            out.worsen(DOWN, f"TLS certificate expired {int(-days)} days ago")
        elif days < check.tls_critical_days:
            out.worsen(DOWN, f"TLS certificate expires in {int(days)} days")
        elif days < check.tls_warn_days:
            out.worsen(DEGRADED, f"TLS certificate expires in {int(days)} days")


def reason(e: BaseException) -> str:
    """A one-line reason. httpx timeouts have an empty message, so fall back to the type."""
    text = " ".join(str(e).split())
    return (text or re.sub(r"(?<!^)(?=[A-Z])", " ", type(e).__name__).lower())[:300]


def request_for(check: config.WebCheck) -> tuple[httpx.URL, dict[str, str]]:
    url, headers = httpx.URL(str(check.url)), {}
    match check:
        case config.OgcCheck(service="features"):
            url = url.copy_merge_params({"f": "json"})
        case config.OgcCheck():
            url = url.copy_merge_params({"SERVICE": check.service, "REQUEST": "GetCapabilities"})
        case config.ArcGISCheck():
            url = url.copy_merge_params({"f": "json"})
            if check.token_env:
                # A header, not ?token=, so the token stays out of server access logs.
                headers["X-Esri-Authorization"] = f"Bearer {os.environ[check.token_env]}"
    return url, headers


async def read_up_to(r: httpx.Response, limit: int) -> tuple[bytes, bool]:
    body = bytearray()
    async for chunk in r.aiter_bytes():
        body += chunk
        if len(body) >= limit:
            return bytes(body[:limit]), False
    return bytes(body), True


def verify(check: config.WebCheck, r: httpx.Response, body: bytes, complete: bool) -> str:
    """Check the content, because GIS servers often report errors with HTTP 200."""
    if isinstance(check, config.HttpCheck):
        if r.status_code not in check.expect_status:
            raise BadReply(f"HTTP {r.status_code}")
        if check.expect_text and check.expect_text.encode() not in body:
            raise BadReply(f"reply does not contain '{check.expect_text}'")
        return f"HTTP {r.status_code}"

    if isinstance(check, config.TileCheck):
        return verify_tile(check, r, body)
    if isinstance(check, config.OgcCheck) and check.service != "features":
        root = xml_root(body)
        if "Exception" in root:
            raise BadReply(f"HTTP {r.status_code}, {root}: {exception_text(body)}")
        if r.status_code != 200:
            raise BadReply(f"HTTP {r.status_code}")
        if not root.endswith("Capabilities"):
            raise BadReply(f"expected {check.service} capabilities, got <{root or 'no XML'}>")
        return f"{check.service} capabilities"

    if r.status_code != 200:
        raise BadReply(f"HTTP {r.status_code}")
    if not complete:
        raise BadReply("service description is over 2 MB")
    try:
        doc = json.loads(body)
    except ValueError:
        raise BadReply("reply is not JSON (a login page?)") from None
    if not isinstance(doc, dict):
        raise BadReply("reply is not a service description")
    if isinstance(check, config.ArcGISCheck):
        if error := doc.get("error"):
            raise BadReply(f"ArcGIS error {error.get('code')}: {error.get('message')}")
        if not {"currentVersion", "layers", "services", "capabilities"} & doc.keys():
            raise BadReply("JSON is not an ArcGIS service description")
        return f"ArcGIS {doc.get('currentVersion', 'service')}"
    if "links" not in doc:
        raise BadReply("JSON is not an OGC API landing page or collection")
    return "OGC API"


IMAGE_MAGIC = (b"\x89PNG", b"\xff\xd8\xff", b"RIFF", b"GIF8")


def verify_tile(check: config.TileCheck, r: httpx.Response, body: bytes) -> str:
    if r.status_code not in (200, 204):
        raise BadReply(f"HTTP {r.status_code}")
    kind = r.headers.get("content-type", "").split(";")[0].strip().lower()
    if not body:
        if check.allow_empty:
            return "empty tile"
        raise BadReply("empty tile")
    if kind.startswith("image/") and body.startswith(IMAGE_MAGIC):
        return f"{kind}, {len(body)} bytes"
    if "protobuf" in kind or "vector-tile" in kind or "x-pbf" in kind:
        return f"vector tile, {len(body)} bytes"
    raise BadReply(f"reply is not a tile ({kind or 'no content type'})")


def xml_root(body: bytes) -> str:
    """Name of the first element, without parsing an untrusted and often huge document.

    Plain searches that only move forward. Regular expressions for the same job take quadratic
    time on input such as a long run of "<!--", and would block every other check.
    """
    text = body[:65536].decode("utf-8", "replace").lstrip("\ufeff")
    at = 0
    while True:
        while at < len(text) and text[at].isspace():
            at += 1
        if text.startswith("<?", at):
            end = text.find("?>", at)
        elif text.startswith("<!--", at):
            end = text.find("-->", at)
        elif text.startswith("<!", at):
            subset, end = text.find("[", at), text.find(">", at)
            if 0 <= subset < end:
                end = text.find(">", text.find("]", subset)) if "]" in text[subset:] else -1
        else:
            m = re.compile(r"<(?:[\w.-]{1,100}:)?([\w.-]{1,100})").match(text, at)
            return m.group(1) if m else ""
        if end < 0:
            return ""
        at = text.find(">", end) + 1


def exception_text(body: bytes) -> str:
    text = re.sub(r"<!\[CDATA\[|\]\]>", "", body[:65536].decode("utf-8", "replace"))
    return " ".join(re.sub(r"<[^<>]*>", " ", text).split())[:200]


async def certificate_expiry(host: str, port: int) -> datetime:
    context = ssl.create_default_context()
    # Reading the date only. Trust is checked by the real request, which does verify.
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    _, writer = await asyncio.open_connection(host, port, ssl=context, server_hostname=host)
    try:
        der = writer.get_extra_info("ssl_object").getpeercert(binary_form=True)
    finally:
        writer.close()
    return x509.load_der_x509_certificate(der).not_valid_after_utc


def disk(check: config.DiskCheck) -> Outcome:
    usage = shutil.disk_usage(check.path)
    # Same figure as `df`: blocks reserved for root do not count as free.
    pct = 100 * usage.used / (usage.used + usage.free)
    out = Outcome(
        UP,
        f"{pct:.0f}% used, {usage.free / 1024**3:.1f} GB free",
        data={"used_pct": round(pct, 1), "free_bytes": usage.free},
    )
    if pct >= check.critical_pct:
        out.worsen(DOWN, f"over {check.critical_pct:g}%")
    elif pct >= check.warn_pct:
        out.worsen(DEGRADED, f"over {check.warn_pct:g}%")
    return out


def heartbeat_age(check: config.HeartbeatCheck, beat: dict | None) -> Outcome:
    if beat is None:
        return Outcome(UNKNOWN, "no heartbeat received yet")
    age = time.time() - beat["received_at"]
    ago = (
        f"{age:.0f} s"
        if age < 120
        else f"{age / 60:.0f} min"
        if age < 7200
        else f"{age / 3600:.0f} h"
    )
    out = Outcome(UP, f"last report {ago} ago", data={"heartbeat_age_s": round(age, 1)})
    out.data |= {
        k: beat[k] for k in ("disk_pct", "queue_depth", "version") if beat.get(k) is not None
    }
    if age > check.max_age:
        out.worsen(DOWN, f"limit {check.max_age} s")
    if (beat.get("disk_pct") or 0) > check.warn_disk_pct:
        out.worsen(DEGRADED, f"disk {beat['disk_pct']:.0f}% used")
    if (beat.get("queue_depth") or 0) > check.warn_queue:
        out.worsen(DEGRADED, f"{beat['queue_depth']} records waiting to upload")
    return out


def backup(check: config.BackupCheck) -> Outcome:
    def manifests(folder: str) -> list[dict]:
        found = [json.loads(p.read_text()) for p in (check.path / folder).glob("*.json")]
        return sorted(found, key=lambda m: m["finished_at"], reverse=True)

    def age_hours(m: dict) -> float:
        return (datetime.now(UTC) - datetime.fromisoformat(m["finished_at"])).total_seconds() / 3600

    dumps = manifests(f"logical/{check.database}")
    if not dumps:
        return Outcome(DOWN, f"no backup of '{check.database}' found")
    last, age = dumps[0], age_hours(dumps[0])
    out = Outcome(
        UP,
        f"last dump {age:.1f} h ago, {max(last['bytes'] / 1024**2, 0.1):.1f} MB",
        data={
            "last_backup_at": last["finished_at"],
            "backup_seconds": last["seconds"],
            "backup_bytes": last["bytes"],
            "backups_kept": len(dumps),
        },
    )
    if age > check.max_age_hours:
        out.worsen(DOWN, f"older than {check.max_age_hours:g} h")
    if len(dumps) > 1 and last["bytes"] < check.min_size_ratio * dumps[1]["bytes"]:
        out.worsen(DEGRADED, "much smaller than the previous dump")

    if check.max_base_age_days is not None:
        bases = manifests("base")
        if not bases:
            out.worsen(DEGRADED, "no base backup, so no point-in-time restore")
        else:
            out.data["last_base_backup_at"] = bases[0]["finished_at"]
            if age_hours(bases[0]) > 24 * check.max_base_age_days:
                out.worsen(DEGRADED, f"base backup older than {check.max_base_age_days:g} days")

    tested = check.path / "restore-test.json"
    if tested.exists():
        result = json.loads(tested.read_text())
        out.data |= {"restore_tested_at": result["finished_at"], "restore_test_ok": result["ok"]}
        if not result["ok"]:
            out.worsen(DOWN, "the last restore test failed")
    return out
