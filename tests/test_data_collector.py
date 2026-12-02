import asyncpg
from factories import col, make_profile, snap, table

from sentinel.collectors.data import collect_data_checks

SECRET = "joao.silva@example.com"


class FakeConn:
    def __init__(self, fail: bool = False) -> None:
        self.fail, self.sql = fail, []

    async def fetch(self, sql: str, *args):
        self.sql.append(sql)
        if self.fail:
            raise asyncpg.exceptions.InsufficientPrivilegeError(f"Key (email)=({SECRET}) denied")
        return [{"email": SECRET, "status": "weird"} for _ in range(10)]

    async def fetchval(self, sql: str, *args):
        self.sql.append(sql)
        return 0


def _snap():
    return snap(table("app.customers", col("email", nullable=True), col("status", nullable=True)))


async def test_checks_hold_counts_only() -> None:
    cfg = make_profile({"data": {"enabled": True, "min_rows_not_null": 5, "domains": {"app.customers.status": ["new"]}}}).data
    conn = FakeConn()
    checks, notes = await collect_data_checks(conn, _snap(), cfg)
    kinds = {(c.check, c.column): c.violations for c in checks}
    assert kinds[("pii:email", "email")] == 10
    assert kinds[("domain", "status")] == 10
    assert kinds[("not_null_candidate", "email")] == 0
    assert SECRET not in repr(checks) and "weird" not in repr(checks) and notes == []
    assert conn.sql[0] == "SELECT email, status::text AS status FROM app.customers LIMIT 1000"


async def test_sensitive_columns_skip_pii_and_errors_leak_nothing() -> None:
    cfg = make_profile({"data": {"enabled": True, "sensitive_columns": ["app.customers.email"]}}).data
    checks, _ = await collect_data_checks(FakeConn(), _snap(), cfg)
    assert not [c for c in checks if c.check.startswith("pii:")]
    checks, notes = await collect_data_checks(FakeConn(fail=True), _snap(), cfg)
    assert checks == [] and notes == ["sample skipped for app.customers (InsufficientPrivilegeError)"]
    assert SECRET not in "".join(notes)


class MixedConn:
    def __init__(self, rows):
        self.rows, self.sql = rows, []

    async def fetch(self, sql: str, *args):
        self.sql.append(sql)
        return self.rows

    async def fetchval(self, sql: str, *args):
        self.sql.append(sql)
        raise asyncpg.exceptions.QueryCanceledError(f"canceled {SECRET}")


async def test_probe_failure_keeps_sample_checks() -> None:
    cfg = make_profile({"data": {"enabled": True, "min_rows_not_null": 5, "natural_keys": {"app.customers": ["email"]}}}).data
    rows = [{"email": SECRET, "status": "x"} for _ in range(10)]
    checks, notes = await collect_data_checks(MixedConn(rows), _snap(), cfg)
    assert {c.check for c in checks} >= {"pii:email", "not_null_candidate"}
    assert notes == ["natural key email skipped for app.customers (QueryCanceledError)"]


async def _pii(values):
    cfg = make_profile({"data": {"enabled": True}}).data
    s = snap(table("app.t", col("note", nullable=True)))
    checks, _ = await collect_data_checks(MixedConn([{"note": v} for v in values]), s, cfg)
    return {c.check: c.violations for c in checks if c.check.startswith("pii:")}


async def test_false_positives_and_weak_hits() -> None:
    assert await _pii(["1700000000000"] * 20) == {}
    assert await _pii(["+55 11 98765 4321"] * 20) == {}
    assert await _pii(["0000000000000"] * 20) == {}
    assert await _pii(["52998224725"] * 20) == {"pii:cpf": 20}
    assert await _pii(["529.982.247-25"] * 2 + ["hello"] * 18) == {"pii:cpf": 2}
    assert await _pii(["52998224725"] * 2 + ["hello"] * 18) == {}


async def test_data_minimization_and_unknown_domain() -> None:
    cfg = make_profile(
        {"data": {"enabled": True, "sensitive_columns": ["app.customers.email"], "domains": {"app.customers.nope": ["a"]}}}
    ).data
    conn = FakeConn()
    _, notes = await collect_data_checks(conn, _snap(), cfg)
    assert conn.sql[0] == "SELECT (email IS NULL) AS email, status FROM app.customers LIMIT 1000"
    assert notes == ["domain app.customers.nope skipped: unknown column"]


class RelConn:
    def __init__(self) -> None:
        self.sql = []

    async def fetchval(self, sql: str, *args):
        self.sql.append(sql)
        return 3 if "NOT EXISTS" in sql else 10


async def test_relationship_probes_run_without_data_enabled_and_keep_counts_only() -> None:
    from sentinel.models import DataCheck  # noqa: F401

    s = snap(table("dw.dim", col("id", "int8")), table("dw.fato", col("id", "int8"), col("id_dim", "int8")))
    p = make_profile(
        {"relationships": [
            {"child": "dw.fato", "columns": ["id_dim"], "parent": "dw.dim", "parent_columns": ["id"]},
            {"child": "dw.fato", "columns": ["id_dim"], "parent": "dw.ghost"},
        ]}
    )
    conn = RelConn()
    checks, notes = await collect_data_checks(conn, s, p.data, p.relationships)
    [c] = checks
    assert (c.check, c.object_name, c.sampled_rows, c.violations) == ("rel_orphans", "rel:dw.fato->dw.dim", 10, 3)
    assert conn.sql[1] == (
        "SELECT count(*) FROM dw.fato c WHERE c.id_dim IS NOT NULL "
        "AND NOT EXISTS (SELECT 1 FROM dw.dim p WHERE p.id = c.id_dim)"
    )
    assert len(notes) == 1 and "rel:dw.fato->dw.ghost skipped" in notes[0]
