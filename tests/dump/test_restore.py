from __future__ import annotations

import logging
import subprocess
from pathlib import Path

import pytest

from sentinel.dump.restore import restored_database
from sentinel.errors import SentinelError
from dump_helpers import custom_header

FIXTURE = Path(__file__).parent.parent / "fixtures" / "dump" / "small.sql"


def cp(rc=0, out="", err=""):
    return subprocess.CompletedProcess([], rc, out, err)


class Fake:
    """Records argv; `rules` is a list of (predicate on joined argv, result | exception | callable)."""

    def __init__(self, rules=None):
        self.calls: list[list[str]] = []
        self.rules = rules or []

    def __call__(self, args, timeout):
        self.calls.append(list(args))
        for pred, result in self.rules:
            if pred(" ".join(args)):
                if callable(result):
                    result = result(args)
                if isinstance(result, Exception):
                    raise result
                return result
        return cp()

    def joined(self):
        return [" ".join(c) for c in self.calls]

    def has(self, text):
        return any(text in j for j in self.joined())

    def password_from_run(self):
        run = next(c for c in self.calls if c[:2] == ["docker", "run"])
        env = next(a for a in run if a.startswith("POSTGRES_PASSWORD="))
        return env.split("=", 1)[1]


def nosleep(_):
    pass


def custom_file(tmp_path, name="a.dump"):
    p = tmp_path / name
    p.write_bytes(custom_header(15))
    return p


def test_plain_sequence():
    f = Fake()
    with restored_database(FIXTURE, runner=f, sleep=nosleep) as r:
        assert r.dsn.startswith("postgresql://postgres:")
        assert r.dsn.endswith("/restored")
        assert "@127.0.0.1:" in r.dsn
        assert r.notes == ()
        assert r.container.startswith("sentinel-dump-")
    j = f.joined()
    assert j[0].startswith("docker version")
    run = next(c for c in f.calls if c[:2] == ["docker", "run"])
    assert "postgres:16" in run
    assert run[run.index("-p") + 1].startswith("127.0.0.1:")
    assert run[run.index("-p") + 1].endswith(":5432")
    assert any(c.startswith("docker cp") and f"{r.container}:/tmp/dump" in c for c in j)
    assert any('CREATE ROLE "Report User" NOLOGIN' in c for c in j)
    assert any('CREATE ROLE "app_owner" NOLOGIN' in c for c in j)
    assert any("psql -q -U postgres -d restored -v ON_ERROR_STOP=0 -f /tmp/dump" in c for c in j)
    assert any(c.endswith("-c ANALYZE") for c in j)
    assert f.calls[-1][:3] == ["docker", "rm", "-f"]
    assert not f.has("pg_restore")


def test_custom_sequence(tmp_path):
    p = custom_file(tmp_path)
    sql = 'ALTER TABLE t OWNER TO "we""ird";\nGRANT ALL ON t TO PUBLIC, postgres;'
    f = Fake([(lambda a: "--schema-only" in a, cp(out=sql))])
    with restored_database(p, runner=f, sleep=nosleep):
        pass
    j = f.joined()
    assert any("postgres:17" in c for c in j)
    assert any("pg_restore --schema-only -f - /tmp/dump" in c for c in j)
    assert any('CREATE ROLE "we""ird" NOLOGIN' in c for c in j)
    assert not any('CREATE ROLE "postgres"' in c for c in j)
    assert any("pg_restore --no-owner -U postgres -d restored /tmp/dump" in c for c in j)


def test_rm_on_success_and_keep_skips_rm():
    f = Fake()
    with restored_database(FIXTURE, runner=f, sleep=nosleep, keep=True):
        pass
    assert not f.has("rm -f")
    f2 = Fake()
    with restored_database(FIXTURE, runner=f2, sleep=nosleep):
        pass
    assert f2.has("rm -f")


def test_rm_on_body_error():
    f = Fake()
    with pytest.raises(RuntimeError):
        with restored_database(FIXTURE, runner=f, sleep=nosleep):
            raise RuntimeError("boom")
    assert f.has("rm -f")


def test_rm_failure_does_not_mask_original_error():
    f = Fake([(lambda a: a.startswith("docker rm"), RuntimeError("rm broke"))])
    with pytest.raises(ValueError, match="orig"):
        with restored_database(FIXTURE, runner=f, sleep=nosleep):
            raise ValueError("orig")


def test_restore_failure_removes_and_hides_password(tmp_path):
    p = custom_file(tmp_path)
    holder = {}

    def leak(args):
        return cp(rc=1, err=f"fatal: password {holder['f'].password_from_run()} rejected")

    f = Fake([(lambda a: "pg_restore --no-owner" in a, leak)])
    holder["f"] = f
    with pytest.raises(SentinelError) as ei:
        with restored_database(p, runner=f, sleep=nosleep):
            pass
    assert f.password_from_run() not in str(ei.value)
    assert "rejected" in str(ei.value)
    assert f.has("rm -f")


def test_restore_timeout_raises_and_hides_password():
    def boom(args):
        return subprocess.TimeoutExpired(args, 1)

    f = Fake([(lambda a: "psql -q" in a, boom)])
    with pytest.raises(SentinelError) as ei:
        with restored_database(FIXTURE, runner=f, sleep=nosleep):
            pass
    assert "timed out" in str(ei.value)
    assert f.password_from_run() not in str(ei.value)
    assert f.has("rm -f")


def test_readiness_timeout():
    sleeps = []
    f = Fake([(lambda a: "pg_isready" in a, cp(rc=2))])
    with pytest.raises(SentinelError, match="did not become ready"):
        with restored_database(FIXTURE, runner=f, sleep=sleeps.append):
            pass
    assert len(sleeps) >= 80 and set(sleeps) == {1}
    assert f.has("rm -f")
    assert not f.has("docker cp")


def test_readiness_eventually_ready():
    state = {"n": 0}

    def isready(args):
        state["n"] += 1
        return cp(rc=0 if state["n"] > 3 else 2)

    f = Fake([(lambda a: "pg_isready" in a, isready)])
    with restored_database(FIXTURE, runner=f, sleep=nosleep):
        pass
    assert state["n"] == 4


def test_docker_missing():
    f = Fake([(lambda a: a.startswith("docker version"), FileNotFoundError("docker"))])
    with pytest.raises(SentinelError, match="Docker is required for --from-dump"):
        with restored_database(FIXTURE, runner=f, sleep=nosleep):
            pass
    assert len(f.calls) == 1


def test_docker_not_running():
    f = Fake([(lambda a: a.startswith("docker version"), cp(rc=1, err="daemon down"))])
    with pytest.raises(SentinelError, match="install or start Docker Desktop"):
        with restored_database(FIXTURE, runner=f, sleep=nosleep):
            pass


def test_unknown_version_needs_flag(tmp_path):
    p = tmp_path / "a.dump"
    p.write_bytes(custom_header(15)[:20])
    f = Fake()
    with pytest.raises(SentinelError, match="--pg-version N"):
        with restored_database(p, runner=f, sleep=nosleep):
            pass
    assert not f.has("docker run")
    f2 = Fake()
    with restored_database(p, pg_major=14, runner=f2, sleep=nosleep):
        pass
    assert f2.has("postgres:14")


def test_docker_run_failure_hides_password_from_stderr():
    def fail(args):
        pw = next(a for a in args if a.startswith("POSTGRES_PASSWORD=")).split("=", 1)[1]
        return cp(rc=125, err=f"cannot start: POSTGRES_PASSWORD={pw} port busy")

    f = Fake([(lambda a: a.startswith("docker run"), fail)])
    with pytest.raises(SentinelError) as ei:
        with restored_database(FIXTURE, runner=f, sleep=nosleep):
            pass
    assert f.password_from_run() not in str(ei.value)
    assert "port busy" in str(ei.value)
    assert f.has("rm -f")


def test_error_count_note_plain():
    err = "psql:x:1: ERROR:  a\npsql:x:2: ERROR:  b\nNOTICE: c"
    f = Fake([(lambda a: "psql -q" in a, cp(err=err))])
    with restored_database(FIXTURE, runner=f, sleep=nosleep) as r:
        assert r.notes == ("restore reported 2 errors; some objects may be missing",)


def test_error_count_note_custom(tmp_path):
    p = custom_file(tmp_path)
    err = "pg_restore: warning: errors ignored on restore: 5"
    f = Fake([(lambda a: "--no-owner" in a, cp(rc=1, err=err))])
    with restored_database(p, runner=f, sleep=nosleep) as r:
        assert r.notes == ("restore reported 5 errors; some objects may be missing",)


def test_keep_logs_name_only(caplog):
    f = Fake()
    lg = logging.getLogger("sentinel.dump")
    lg.addHandler(caplog.handler)
    lg.setLevel(logging.INFO)
    try:
        with restored_database(FIXTURE, runner=f, sleep=nosleep, keep=True) as r:
            pw = f.password_from_run()
    finally:
        lg.removeHandler(caplog.handler)
    text = " ".join(rec.getMessage() + str(getattr(rec, "ctx", "")) for rec in caplog.records)
    assert r.container in text
    assert pw not in text


def test_plain_dump_with_database_uses_its_dbname(tmp_path):
    p = tmp_path / "c.sql"
    p.write_text(
        "-- PostgreSQL database dump\n-- Dumped from database version 16.4\nCREATE DATABASE vendas;\n\\connect vendas\n",
        encoding="utf-8",
    )
    f = Fake()
    with restored_database(p, runner=f, sleep=nosleep) as r:
        assert r.dsn.endswith("/vendas")
        assert r.dbname == "vendas"
    assert any(c.endswith("-d vendas -c ANALYZE") for c in f.joined())


def test_precomputed_info_is_used(monkeypatch):
    from sentinel.dump import restore
    from sentinel.dump.inspect import DumpInfo

    def boom(_):
        raise AssertionError("inspected twice")

    monkeypatch.setattr(restore, "inspect_dump", boom)
    with restored_database(FIXTURE, info=DumpInfo("plain", 15, None, frozenset()), runner=Fake(), sleep=nosleep):
        pass


def test_unsupported_version_hint(tmp_path):
    p = custom_file(tmp_path)
    err = "pg_restore: error: unsupported version (1.16) in file header"
    f = Fake([(lambda a: "--no-owner" in a, cp(rc=1, err=err))])
    with pytest.raises(SentinelError, match=r"pass --pg-version N \(the pg_dump client version\)"):
        with restored_database(p, runner=f, sleep=nosleep):
            pass


def test_rm_nonzero_is_logged(caplog):
    f = Fake([(lambda a: a.startswith("docker rm"), cp(rc=1, err="no such"))])
    lg = logging.getLogger("sentinel.dump")
    lg.addHandler(caplog.handler)
    try:
        with restored_database(FIXTURE, runner=f, sleep=nosleep):
            pass
    finally:
        lg.removeHandler(caplog.handler)
    assert any(rec.getMessage() == "dump_container_remove_failed" for rec in caplog.records)


def test_keep_failure_names_container(tmp_path):
    p = custom_file(tmp_path)
    f = Fake([(lambda a: "--no-owner" in a, cp(rc=1, err="bad"))])
    with pytest.raises(SentinelError) as ei:
        with restored_database(p, runner=f, sleep=nosleep, keep=True):
            pass
    name = next(c for c in f.calls if c[:2] == ["docker", "run"])[4]
    assert f"docker rm -f {name}" in str(ei.value)
    assert not f.has("rm -f")


def test_keyboard_interrupt_removes_container():
    f = Fake()
    with pytest.raises(KeyboardInterrupt):
        with restored_database(FIXTURE, runner=f, sleep=nosleep):
            raise KeyboardInterrupt
    assert f.has("rm -f")


def test_docker_cp_uses_resolved_path(monkeypatch):
    monkeypatch.chdir(FIXTURE.parent)
    f = Fake()
    with restored_database(Path("small.sql"), runner=f, sleep=nosleep):
        pass
    cp_call = next(c for c in f.calls if c[:2] == ["docker", "cp"])
    assert Path(cp_call[2]).is_absolute()
