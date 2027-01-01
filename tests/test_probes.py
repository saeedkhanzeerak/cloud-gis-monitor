"""Probes against fake GIS servers, including the ways real ones fail with HTTP 200."""

import asyncio
import json
import ssl
import time
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from pydantic import TypeAdapter

from gismon import probes
from gismon.config import AnyCheck
from gismon.probes import Prober, xml_root

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 50


def check(**fields):
    if fields["type"] in ("http", "ogc", "arcgis", "tile"):
        fields = {"url": "http://gis.test/svc"} | fields
    return TypeAdapter(AnyCheck).validate_python({"timeout": 2, "interval": 60} | fields)


async def probe(c, reply):
    handler = reply if callable(reply) else lambda _: reply
    return await Prober(httpx.AsyncClient(transport=httpx.MockTransport(handler))).run(c)


def reply(status=200, body="", kind="application/json"):
    body = json.dumps(body) if isinstance(body, dict | list) else body
    return httpx.Response(status, content=body, headers={"content-type": kind})


WMS = '<?xml version="1.0"?><!-- x --><!DOCTYPE WMT SYSTEM "a.dtd" [<!ELEMENT a EMPTY>]>\n'


@pytest.mark.parametrize(
    ("fields", "answer", "status", "message"),
    [
        ({"type": "http"}, reply(body="ok"), "up", "HTTP 200"),
        ({"type": "http"}, reply(503), "down", "HTTP 503"),
        ({"type": "http", "expect_status": [401]}, reply(401), "up", "HTTP 401"),
        ({"type": "http", "expect_text": "ready"}, reply(body="no"), "down", "does not contain"),
        # OGC
        (
            {"type": "ogc", "service": "WMS"},
            reply(body=WMS + '<WMS_Capabilities version="1.3.0">', kind="text/xml"),
            "up",
            "WMS capabilities",
        ),
        (
            {"type": "ogc", "service": "WFS"},
            reply(body="<wfs:WFS_Capabilities xmlns:wfs='x'/>"),
            "up",
            "WFS capabilities",
        ),
        (
            {"type": "ogc", "service": "WFS"},
            reply(body="<ows:ExceptionReport><ows:ExceptionText>No store</ows:ExceptionText>"),
            "down",
            "No store",
        ),
        (
            {"type": "ogc", "service": "WMS"},
            reply(body="<ServiceExceptionReport><![CDATA[msLoadMap(): bad]]>"),
            "down",
            "msLoadMap",
        ),
        ({"type": "ogc", "service": "WMS"}, reply(body="<html>Login"), "down", "got <html>"),
        ({"type": "ogc", "service": "features"}, reply(body={"links": []}), "up", "OGC API"),
        ({"type": "ogc", "service": "features"}, reply(body={"a": 1}), "down", "landing page"),
        # ArcGIS
        (
            {"type": "arcgis"},
            reply(body={"currentVersion": 11.3, "layers": []}),
            "up",
            "ArcGIS 11.3",
        ),
        (
            {"type": "arcgis"},
            reply(body={"error": {"code": 499, "message": "Token Required"}}),
            "down",
            "499: Token Required",
        ),
        ({"type": "arcgis"}, reply(body="<html>"), "down", "not JSON"),
        ({"type": "arcgis"}, reply(body=[1]), "down", "not a service"),
        # Tiles
        ({"type": "tile"}, reply(body=PNG, kind="image/png"), "up", "image/png"),
        ({"type": "tile"}, reply(body="<x>", kind="image/png"), "down", "not a tile"),
        ({"type": "tile"}, reply(body="<x>", kind="text/xml"), "down", "not a tile"),
        (
            {"type": "tile"},
            reply(body=b"\x1a\x02", kind="application/vnd.mapbox-vector-tile"),
            "up",
            "vector tile",
        ),
        ({"type": "tile"}, reply(204), "down", "empty tile"),
        ({"type": "tile", "allow_empty": True}, reply(204), "up", "empty tile"),
    ],
)
async def test_content_is_checked(fields, answer, status, message):
    out = await probe(check(**fields), answer)
    assert (out.status, message in out.message) == (status, True), out
    assert out.latency_ms is not None


async def test_request_is_built_for_each_service(monkeypatch):
    seen = []

    def server(request):
        seen.append(request)
        return reply(body={"currentVersion": 11, "links": []})

    monkeypatch.setenv("MY_TOKEN", "secret-token")
    url = "http://gis.test/svc?map=/a.map"
    await probe(check(type="ogc", service="WMS", url=url), server)
    await probe(check(type="arcgis", url=url, token_env="MY_TOKEN"), server)
    assert dict(seen[0].url.params) == {
        "map": "/a.map",
        "SERVICE": "WMS",
        "REQUEST": "GetCapabilities",
    }
    assert seen[1].headers["x-esri-authorization"] == "Bearer secret-token"
    assert "secret-token" not in str(seen[1].url)


async def test_slow_reply_is_degraded_and_no_reply_is_down():
    async def slow(_):
        await asyncio.sleep(0.05)
        return reply()

    out = await probe(check(type="http", warn_ms=10), slow)
    assert (out.status, out.message.startswith("HTTP 200; slow")) == ("degraded", True)

    async def never(_):
        await asyncio.sleep(5)

    out = await probe(check(type="http", timeout=0.1), never)
    assert (out.status, out.message) == ("down", "no answer within 0.1 s")

    def refuse(_):
        raise httpx.ConnectTimeout("")

    out = await probe(check(type="http"), refuse)
    assert (out.status, out.message) == ("down", "connect timeout")


async def test_huge_reply_is_not_read_to_the_end():
    sent = 0

    async def endless():
        nonlocal sent
        while True:
            sent += 65536
            yield b"<WMS_Capabilities>" + b" " * 65518

    out = await probe(check(type="ogc", service="WMS"), httpx.Response(200, content=endless()))
    assert out.status == "up"
    assert sent <= probes.MAX_BODY + 65536


def test_xml_root_is_quick_on_hostile_input():
    start = time.perf_counter()
    assert xml_root(b"<!DOCTYPE a [" * 5000) == ""
    assert xml_root(b"<!--" * 16000) == ""
    assert xml_root(b"<?" * 32000) == ""
    assert xml_root(b"<?a?>" * 13000) == ""
    assert xml_root(b"<!DOCTYPE a []>" * 4000) == ""
    probes.exception_text(b"<" * 65536)
    assert time.perf_counter() - start < 2


def certificate(tmp_path, days: float) -> ssl.SSLContext:
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = datetime.now(UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(1)
        .not_valid_before(now - timedelta(days=400))
        .not_valid_after(now + timedelta(days=days))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), False)
        .sign(key, hashes.SHA256())
    )
    pem = tmp_path / "server.pem"
    pem.write_bytes(
        cert.public_bytes(serialization.Encoding.PEM)
        + key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(pem)
    return context


@pytest.mark.parametrize(
    ("days", "trusted", "status", "message"),
    [
        (90, True, "up", "HTTP 200"),
        (10.5, True, "degraded", "expires in 10 days"),
        (3.5, True, "down", "expires in 3 days"),
        (-2, True, "down", "expired 2 days ago"),
        (90, False, "down", "CERTIFICATE_VERIFY_FAILED"),
    ],
)
async def test_certificate_expiry_over_real_tls(tmp_path, days, trusted, status, message):
    async def serve(reader, writer):
        await reader.readuntil(b"\r\n\r\n")
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")
        await writer.drain()
        writer.close()

    context = certificate(tmp_path, days)
    server = await asyncio.start_server(serve, "localhost", 0, ssl=context)
    port = server.sockets[0].getsockname()[1]
    trust = ssl.create_default_context(cafile=tmp_path / "server.pem" if trusted else None)
    async with server:
        prober = Prober(httpx.AsyncClient(verify=trust, trust_env=False))
        out = await prober.run(check(type="http", url=f"https://localhost:{port}/"))
        await prober.close()
    assert out.status == status, out
    assert message in out.message
    # The date is known even when the certificate has expired or is not trusted.
    assert abs(out.data["tls_days"] - days) < 0.2


def test_disk_thresholds(tmp_path):
    used = probes.disk(check(type="disk", path=tmp_path)).data["used_pct"]
    assert 0 <= used <= 100
    low = check(type="disk", path=tmp_path, warn_pct=0, critical_pct=101)
    assert probes.disk(low).status == "degraded"
    assert probes.disk(check(type="disk", path=tmp_path, critical_pct=0)).status == "down"


async def test_missing_disk_is_down(tmp_path):
    out = await Prober().run(check(type="disk", path=tmp_path / "gone"))
    assert (out.status, "No such file" in out.message) == ("down", True)


@pytest.mark.parametrize(
    ("beat", "status"),
    [
        (None, "unknown"),
        ({"age": 5, "disk_pct": 40, "queue_depth": 0}, "up"),
        ({"age": 5, "disk_pct": 95}, "degraded"),
        ({"age": 5, "queue_depth": 5000}, "degraded"),
        ({"age": 500, "disk_pct": 95}, "down"),
    ],
)
def test_heartbeat(beat, status):
    if beat:
        beat["received_at"] = time.time() - beat.pop("age")
    out = probes.heartbeat_age(check(type="heartbeat"), beat)
    assert out.status == status


class TestBackup:
    """The monitor's reading of the manifests that scripts/backup.sh writes."""

    def manifest(self, root, hours_ago, size=1000, folder="logical/gis"):
        at = datetime.now(UTC) - timedelta(hours=hours_ago)
        path = root / folder / f"{at:%Y%m%dT%H%M%SZ}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        body = {"finished_at": f"{at:%Y-%m-%dT%H:%M:%SZ}", "seconds": 4, "bytes": size}
        path.write_text(json.dumps(body))

    def run(self, root, **fields):
        return probes.backup(check(type="backup", path=root, database="gis", **fields))

    def test_none(self, tmp_path):
        assert self.run(tmp_path).status == "down"

    def test_good(self, tmp_path):
        self.manifest(tmp_path, 5)
        self.manifest(tmp_path, 29)
        self.manifest(tmp_path, 30, folder="base")
        out = self.run(tmp_path)
        assert (out.status, out.data["backups_kept"]) == ("up", 2), out

    def test_old(self, tmp_path):
        self.manifest(tmp_path, 30)
        assert "older than 26 h" in self.run(tmp_path).message

    def test_shrunk(self, tmp_path):
        self.manifest(tmp_path, 1, size=100)
        self.manifest(tmp_path, 25, size=1000)
        out = self.run(tmp_path, max_base_age_days=None)
        assert (out.status, "much smaller" in out.message) == ("degraded", True)

    def test_no_base_backup(self, tmp_path):
        self.manifest(tmp_path, 1)
        assert "no base backup" in self.run(tmp_path).message

    def test_failed_restore_test(self, tmp_path):
        self.manifest(tmp_path, 1)
        result = {"finished_at": "2027-01-01T00:00:00Z", "ok": False}
        (tmp_path / "restore-test.json").write_text(json.dumps(result))
        out = self.run(tmp_path, max_base_age_days=None)
        assert (out.status, "restore test failed" in out.message) == ("down", True)
