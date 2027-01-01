"""Backup and restore drills on a throw-away PostgreSQL server that this file starts itself.

Needs the PostgreSQL 16 server programs and PostGIS on this machine. Set PG_BIN if they are not
in /usr/lib/postgresql/16/bin.
"""

import json
import os
import re
import shutil
import socket
import subprocess
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).parents[1] / "scripts"
PG_BIN = os.environ.get("PG_BIN", "/usr/lib/postgresql/16/bin")
ROOT = os.geteuid() == 0


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Server:
    def __init__(self, home: Path):
        self.home, self.data, self.backups = home, home / "data", home / "backups"
        self.port = free_port()
        self.backups.mkdir()
        # A copy, because the postgres user may not be allowed to read the checkout.
        self.scripts = Path(shutil.copytree(SCRIPTS, home / "scripts"))
        if ROOT:
            subprocess.run(["chown", "-R", "postgres", home], check=True)

    def run(self, *args, ok=True, **env) -> subprocess.CompletedProcess:
        full = {
            "PATH": f"{PG_BIN}:/usr/bin:/bin",
            "PGHOST": str(self.home),
            "PGPORT": str(self.port),
            "PGUSER": "postgres",
            "BACKUP_ROOT": str(self.backups),
            "LC_ALL": "C.UTF-8",
        } | {k: str(v) for k, v in env.items()}
        command = [*(["runuser", "-u", "postgres", "--"] if ROOT else []), "env", "-i"]
        command += [f"{k}={v}" for k, v in full.items()]
        r = subprocess.run(
            [*command, *map(str, args)], capture_output=True, text=True, cwd=self.home
        )
        if ok:
            assert r.returncode == 0, r.stderr
        return r

    def script(self, name, *args, **options):
        return self.run(self.scripts / name, *args, **options)

    def sql(self, query, db="gis", **options) -> str:
        args = ("psql", "-XAtq", "-v", "ON_ERROR_STOP=1", "-d", db, "-c", query)
        return self.run(*args, **options).stdout.strip()

    def start(self, data=None, port=None):
        settings = f"-p {port or self.port} -k {self.home} -c listen_addresses=''"
        if data:
            settings += " -c archive_mode=off"
        log = self.home / f"log-{port or self.port}"
        self.run("pg_ctl", "-D", data or self.data, "-l", log, "-o", settings, "-w", "start")

    def stop(self, data=None):
        self.run("pg_ctl", "-D", data or self.data, "-m", "immediate", "stop", ok=False)


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    if not Path(PG_BIN, "postgres").exists():
        (pytest.fail if os.environ.get("CI") else pytest.skip)("no PostgreSQL server programs")
    home = tmp_path_factory.mktemp("pg")
    for parent in [home, *home.parents][:3]:
        parent.chmod(0o755)
    s = Server(home)
    s.run("initdb", "-D", s.data, "-A", "trust", "-U", "postgres", "--data-checksums")
    conf = (
        "wal_level = replica\narchive_mode = on\nfsync = off\n"
        f"archive_command = 'BACKUP_ROOT={s.backups} {s.scripts}/archive-wal.sh %p %f'\n"
    )
    s.run("bash", "-c", f"cat >> {s.data}/postgresql.conf <<'EOF'\n{conf}EOF")
    s.start()
    s.sql("CREATE ROLE gis_owner", db="postgres")
    s.sql("CREATE DATABASE gis OWNER gis_owner", db="postgres")
    s.sql("CREATE EXTENSION postgis")
    s.sql(
        """CREATE TABLE asset AS SELECT g AS id, ST_SetSRID(ST_MakePoint(g % 180, g % 90), 4326)
           ::geometry(Point, 4326) AS geom FROM generate_series(1, 5000) AS g;
           CREATE INDEX asset_geom_idx ON asset USING gist (geom);"""
    )
    yield s
    s.stop()


def manifests(server, folder="logical/gis"):
    return sorted((server.backups / folder).glob("*.json"))


FINGERPRINT = (
    "SELECT count(*) || md5(string_agg(id || ST_AsEWKT(geom), ',' ORDER BY id)) FROM asset"
)


def test_backup_restores_to_the_same_data(server):
    server.script("backup.sh", "gis")
    manifest = json.loads(manifests(server)[-1].read_text())
    assert manifest["bytes"] > 10_000
    dump = server.backups / "logical/gis" / manifest["file"]
    # The monitor runs as another user: it can read the manifest, but never the data.
    assert manifests(server)[-1].stat().st_mode & 0o777 == 0o644
    assert dump.stat().st_mode & 0o777 == 0o600
    assert "CREATE ROLE gis_owner" in dump.with_suffix(".globals.sql").read_text()

    before = server.sql(FINGERPRINT)
    server.script("restore.sh", "gis", "--to", "gis_copy")
    assert server.sql(FINGERPRINT, db="gis_copy") == before
    assert server.sql("SELECT count(*) FROM pg_indexes WHERE indexname = 'asset_geom_idx'",
                      db="gis_copy") == "1"  # fmt: skip
    again = server.script("restore.sh", "gis", "--to", "gis_copy", ok=False)
    assert again.returncode == 1
    assert "database exists" in again.stderr
    server.sql("DROP DATABASE gis_copy", db="postgres")


def test_replace_swaps_and_keeps_the_old_database(server):
    before = server.sql(FINGERPRINT)
    server.sql("DELETE FROM asset WHERE id > 10")
    server.script("restore.sh", "gis", "--replace")
    assert server.sql(FINGERPRINT) == before
    owner = "SELECT pg_get_userbyid(datdba) FROM pg_database WHERE datname = 'gis'"
    assert server.sql(owner, db="postgres") == "gis_owner"
    old = server.sql("SELECT datname FROM pg_database WHERE datname ~ '_before_'", db="postgres")
    assert server.sql("SELECT count(*) FROM asset", db=old) == "10"
    server.sql(f"DROP DATABASE {old}", db="postgres")


def test_damaged_backup_is_refused_and_nothing_changes(server):
    server.script("backup.sh", "gis")
    name = manifests(server)[-1].stem
    dump = server.backups / f"logical/gis/{name}.dump"
    server.run("bash", "-c", f"printf X | dd of={dump} bs=1 seek=9000 conv=notrunc")
    before = server.sql(FINGERPRINT)
    r = server.script("restore.sh", "gis", "--replace", ok=False)
    assert (r.returncode, "does not match its checksum" in r.stderr) == (1, True)
    assert server.sql(FINGERPRINT) == before
    r = server.script("restore-test.sh", "gis", ok=False)
    assert r.returncode != 0
    assert json.loads((server.backups / "restore-test.json").read_text())["ok"] is False
    manifests(server)[-1].unlink()


def test_restore_test_passes_and_cleans_up(server):
    server.script("restore-test.sh", "gis")
    report = json.loads((server.backups / "restore-test.json").read_text())
    assert report["ok"] is True
    assert int(re.search(r"(\d+) rows", report["detail"])[1]) >= 5000
    left = "SELECT count(*) FROM pg_database WHERE datname ~ 'restore_test'"
    assert server.sql(left, db="postgres") == "0"


def test_failed_backup_leaves_no_manifest_and_old_backups_stay(server):
    before = manifests(server)
    r = server.script("backup.sh", "no_such_db", ok=False)
    assert r.returncode != 0
    assert not manifests(server, "logical/no_such_db")
    r = server.script("backup.sh", "gis", ok=False, PGPORT=1)
    assert r.returncode != 0
    assert manifests(server) == before
    for line in r.stderr.splitlines():
        if line.startswith("{"):
            json.loads(line)


def test_bad_arguments(server):
    for args in (("gis",), ("gis", "--to"), ("gis", "--to", "a", "--replace"), ("gis", "--x")):
        r = server.script("restore.sh", *args, ok=False)
        assert (r.returncode, "restore.sh <database> --list" in r.stderr) == (2, True), args
    assert server.script("backup.sh", "a;b", ok=False).returncode == 1


def select_expired(stamps, *keep) -> list[str]:
    command = f"source {SCRIPTS}/lib.sh; select_expired {' '.join(map(str, keep))}"
    r = subprocess.run(
        ["bash", "-euc", command], input="\n".join(stamps), capture_output=True, text=True
    )
    assert r.returncode == 0, r.stderr
    return r.stdout.split()


def test_rotation_keeps_days_weeks_and_months():
    start = datetime(2026, 1, 1, 2, tzinfo=UTC)
    stamps = [f"{start + timedelta(days=d):%Y%m%dT%H%M%SZ}" for d in range(365)]
    kept = sorted(set(stamps) - set(select_expired(stamps, 7, 4, 6)))
    dates = [s[:8] for s in kept]
    assert dates[-7:] == [f"202612{d}" for d in range(25, 32)]  # the last seven days
    assert {"20261220", "20261213"} <= set(dates)  # Sundays: the newest of earlier weeks
    assert {"20261130", "20261031", "20260930", "20260831", "20260731"} <= set(dates)
    assert len(kept) == 7 + 2 + 5


def test_rotation_is_stable_from_day_to_day():
    """Rotating every day must end with the same backups as rotating once at the end."""
    start, kept = datetime(2026, 1, 1, 2, tzinfo=UTC), []
    for d in range(200):
        kept.append(f"{start + timedelta(days=d):%Y%m%dT%H%M%SZ}")
        kept = sorted(set(kept) - set(select_expired(kept, 3, 2, 4)))
    months = {s[:6] for s in kept}
    assert len(months) == 4
    assert len(kept) <= 9


def test_rotation_keeps_everything_from_the_last_48_hours():
    morning, noon = "20260103T020000Z", "20260103T120000Z"
    stamps = ["20260101T020000Z", "20260102T020000Z", morning, noon]
    # The backup taken by hand at noon must not replace the one from that morning.
    assert select_expired(stamps, 1, 0, 0) == ["20260101T020000Z"]
    assert select_expired(stamps, 0, 0, 0) == ["20260101T020000Z"]


def test_rotation_ignores_other_names():
    assert select_expired(["rubbish", "20260102T020000Z"], 0, 0, 0) == []
    assert select_expired([], 7, 4, 6) == []


def test_same_wal_twice_is_fine_but_other_content_is_refused(server):
    wal = server.home / "000000990000000000000001"
    server.run("bash", "-c", f"echo one > {wal}")
    for _ in range(2):
        server.script("archive-wal.sh", wal, wal.name)
    server.run("bash", "-c", f"echo two > {wal}")
    r = server.script("archive-wal.sh", wal, wal.name, ok=False)
    assert (r.returncode, "different content" in r.stderr) == (1, True)
    (server.backups / f"wal/{wal.name}.gz").unlink()


def test_point_in_time_restore_undoes_a_dropped_table(server):
    server.script("base-backup.sh")
    time.sleep(1.1)  # a target must be later than the end of the base backup
    server.sql("INSERT INTO asset SELECT 9999, ST_SetSRID(ST_MakePoint(1, 1), 4326)")
    expected = server.sql(FINGERPRINT)
    time.sleep(0.2)
    moment = server.sql("SELECT clock_timestamp()")
    time.sleep(0.2)
    server.sql("DROP TABLE asset")
    server.sql("SELECT pg_switch_wal()")
    wait_for_archive(server)

    target, port = server.home / "restored", free_port()
    server.script("restore-pitr.sh", "--pgdata", target, "--time", moment)
    server.start(target, port)
    try:
        for _ in range(50):
            if server.sql("SELECT pg_is_in_recovery()", PGPORT=port) == "f":
                break
            time.sleep(0.2)
        # The row written after the base backup is there, and so is the dropped table.
        assert server.sql(FINGERPRINT, PGPORT=port) == expected
        assert server.sql("SELECT count(*) FROM asset WHERE id = 9999", PGPORT=port) == "1"
    finally:
        server.stop(target)
    gone = server.sql("SELECT to_regclass('asset') IS NULL")
    assert gone == "t"  # the live server was not touched

    r = server.script("restore-pitr.sh", "--pgdata", target, ok=False)
    assert "not empty" in r.stderr
    r = server.script("restore-pitr.sh", "--pgdata", target, "--start", ok=False)
    assert "holds another restore" in r.stderr
    early = ("--pgdata", server.home / "early", "--time", "2020-01-01")
    r = server.script("restore-pitr.sh", *early, ok=False)
    assert "no base backup finished before" in r.stderr


def wait_for_archive(server):
    done = """SELECT last_archived_wal >= pg_walfile_name(pg_current_wal_lsn() - 16777216)
              FROM pg_stat_archiver"""
    for _ in range(100):
        if server.sql(done, db="postgres") == "t":
            return
        time.sleep(0.1)
    raise AssertionError("WAL was not archived")


def test_old_base_backups_and_their_wal_are_removed(server):
    server.sql("SELECT pg_switch_wal()", db="postgres")
    wal = server.backups / "wal"
    oldest = min(p.name for p in wal.glob("0*.gz"))
    for _ in range(3):
        time.sleep(1.1)
        server.script("base-backup.sh", KEEP_BASE=2)
        server.sql("SELECT pg_switch_wal()", db="postgres")
        wait_for_archive(server)
    time.sleep(1.1)
    last = server.script("base-backup.sh", KEEP_BASE=2)
    assert "old WAL removed" in last.stderr
    assert len(manifests(server, "base")) == 2
    assert len([p for p in (server.backups / "base").iterdir() if p.is_dir()]) == 2
    assert min(p.name for p in wal.glob("0*.gz")) > oldest

    # What was kept is enough to restore.
    target = server.home / "after-prune"
    server.script("restore-pitr.sh", "--pgdata", target)
    port = free_port()
    server.start(target, port)
    assert server.sql("SELECT 1", db="postgres", PGPORT=port) == "1"
    server.stop(target)
