import pytest
from factories import make_profile

from sentinel.db import _describe, connect_readonly, dsn_from_env
from sentinel.errors import SentinelError
from sentinel.models import Category


def test_missing_dsn_env_explains_what_to_set(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SENTINEL_DSN", raising=False)
    with pytest.raises(SentinelError, match="Set the SENTINEL_DSN environment variable"):
        dsn_from_env(make_profile())


def test_dsn_env_name_comes_from_the_profile(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ACME_DB", "postgresql://u@h/db")
    assert dsn_from_env(make_profile({"connection": {"dsn_env": "ACME_DB"}})) == "postgresql://u@h/db"


async def test_unreachable_database_gives_an_instructive_error() -> None:
    with pytest.raises(SentinelError, match="Could not connect to PostgreSQL"):
        await connect_readonly("postgresql://u:p@127.0.0.1:1/db", 1000)


async def test_malformed_dsn_gives_an_instructive_error() -> None:
    with pytest.raises(SentinelError, match="Could not connect to PostgreSQL"):
        await connect_readonly("not a dsn://", 1000)


def test_describe_is_ascii_safe() -> None:
    text = _describe(ValueError("conexão"))
    assert text.startswith("ValueError: ")
    assert text.isascii()


def test_dsn_target_ignores_credentials_and_distinguishes_databases() -> None:
    from sentinel.db import dsn_target

    a = dsn_target("postgresql://u:secret1@Host.Example:5432/shop")
    b = dsn_target("postgresql://other:different@host.example:5432/shop")
    assert a == b
    assert len(a) == 16
    assert "secret1" not in a
    assert dsn_target("postgresql://u:secret1@host.example:5432/other") != a
    assert dsn_target("postgresql://u@host.example/shop") == a  # default port


@pytest.mark.parametrize(
    ("categories", "collected"),
    [(None, True), ({Category.DAT}, True), ({Category.STR, Category.DAT}, True), ({Category.STR}, False)],
)
async def test_data_checks_only_collected_when_dat_is_selected(
    monkeypatch: pytest.MonkeyPatch, categories: set[Category] | None, collected: bool
) -> None:
    from factories import snap, table

    from sentinel import db

    calls: list[str] = []

    class Conn:
        async def close(self) -> None:
            calls.append("close")

    async def fake_connect(dsn, timeout):
        return Conn()

    async def fake_collect(conn, **kw):
        return snap(table("app.t"))

    async def fake_data(conn, snapshot, cfg, relationships=None):
        calls.append("data")
        return [], []

    monkeypatch.setattr(db, "connect_readonly", fake_connect)
    monkeypatch.setattr(db, "collect_snapshot", fake_collect)
    monkeypatch.setattr(db, "collect_data_checks", fake_data)
    profile = make_profile({"data": {"enabled": True}})
    await db.snapshot_from_dsn("postgresql://x@y/z", profile, None, categories)
    assert ("data" in calls) is collected
    disabled = make_profile()
    calls.clear()
    await db.snapshot_from_dsn("postgresql://x@y/z", disabled, None, None)
    assert "data" not in calls


def test_tag_prefixes_every_sentinel_query_once() -> None:
    from sentinel.db import tag
    from sentinel.models import SENTINEL_MARKER

    assert tag("SELECT 1") == f"{SENTINEL_MARKER} SELECT 1"
    assert tag(tag("SELECT 1")) == f"{SENTINEL_MARKER} SELECT 1"


async def test_relationships_trigger_data_probe_even_when_data_disabled(monkeypatch) -> None:
    from factories import make_profile, snap, table

    from sentinel import db

    calls = []

    async def fake_connect(dsn, timeout_ms):
        class C:
            async def close(self):
                pass

        return C()

    async def fake_collect(conn, **kw):
        return snap(table("app.t"))

    async def fake_data(conn, snapshot, cfg, relationships=None):
        calls.append(len(relationships))
        return [], []

    monkeypatch.setattr(db, "connect_readonly", fake_connect)
    monkeypatch.setattr(db, "collect_snapshot", fake_collect)
    monkeypatch.setattr(db, "collect_data_checks", fake_data)
    rels = {"relationships": [{"child": "a.b", "columns": ["x"], "parent": "a.c"}]}
    await db.snapshot_from_dsn("postgresql://x@y/z", make_profile(rels), None, None)
    assert calls == [1]
