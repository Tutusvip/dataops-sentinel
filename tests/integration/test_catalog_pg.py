import os
from collections.abc import AsyncIterator
from pathlib import Path

import asyncpg
import pytest
from factories import make_profile

from sentinel.collectors.catalog import collect_snapshot
from sentinel.db import connect_readonly
from sentinel.engine import evaluate
from sentinel.models import Snapshot

pytestmark = pytest.mark.integration

DSN = os.environ.get("SENTINEL_TEST_DSN", "postgresql://sentinel:sentinel@localhost:54329/sentinel_test")
SQL = Path(__file__).with_name("bad_db.sql").read_text(encoding="utf-8")
LAYERED = {
    "layers": [
        {"name": "staging", "schema": "staging", "prefix": "stg_", "reads_from": []},
        {"name": "marts", "schema": "marts", "prefix": ["dim_", "fct_"], "reads_from": ["staging", "marts"]},
    ]
}


@pytest.fixture
async def conn() -> AsyncIterator[asyncpg.Connection]:
    try:
        admin = await asyncpg.connect(DSN, timeout=3)
    except (OSError, asyncpg.PostgresError) as exc:
        pytest.skip(f"PostgreSQL not available ({exc}); run: docker compose up -d --wait")
    try:
        if await admin.fetchval("SELECT current_database()") != "sentinel_test":
            await admin.close()
            pytest.skip("refusing to load bad_db.sql into a database not named sentinel_test")
        await admin.execute(SQL)
        await admin.execute("SELECT pg_stat_statements_reset()")
        await admin.execute("SELECT * FROM app.orders WHERE lower(status) = 'abc'")
    finally:
        await admin.close()
    readonly = await connect_readonly(DSN, 5000)
    yield readonly
    await readonly.close()


async def _snapshot(conn: asyncpg.Connection) -> Snapshot:
    return await collect_snapshot(conn, schemas=["app", "staging", "marts", "public"])


async def test_snapshot_shapes(conn: asyncpg.Connection) -> None:
    s = await _snapshot(conn)
    orders = s.table("app.orders")
    assert orders.kind == "table"
    assert orders.primary_key == ("order_id",)
    assert orders.column("placed").udt_name == "timestamp"
    assert orders.column("order_id").default.startswith("nextval(")
    assert orders.comment == "Orders"
    assert s.table("app.events").kind == "table"
    assert s.table("app.events_2026") is None  # partitions are not duplicated
    assert s.table("staging.stg_orders").kind == "view"
    expression = next(i for i in s.indexes if i.name == "customers_lower_name_idx")
    assert expression.columns == ()
    by_name = {i.name: i for i in s.indexes}
    assert by_name["orders_pkey"].is_constraint is True
    assert by_name["orders_status_a"].is_constraint is False
    assert s.table("app.events").is_partitioned is True
    assert s.table("app.orders").is_partitioned is False
    assert {(f.table_fqn, f.columns, f.ref_fqn) for f in s.foreign_keys} == {
        ("app.orders", ("customer_id",), "app.customers"),
        ("app.events", ("customer_id",), "app.customers"),
    }
    edges = {(d.source, d.target) for d in s.dependencies}
    assert ("staging.stg_orders_enriched", "staging.stg_orders") in edges
    assert ("staging.stg_orders", "app.orders") in edges
    assert Snapshot.from_json(s.to_json()) == s


async def test_audit_finds_the_planted_violations(conn: asyncpg.Connection) -> None:
    ev = evaluate(await _snapshot(conn), make_profile(LAYERED))
    found = {(f.rule_id, f.object_name) for f in ev.findings}
    expected = {
        ("NAM_PK_NAME", "app.orders"),
        ("STR_IDENTITY", "app.orders.order_id"),
        ("STR_FK_NOT_INDEXED", "app.orders.customer_id"),
        ("STR_FK_NOT_INDEXED", "app.events.customer_id"),
        ("NAM_RESERVED_WORD", "app.orders.user"),
        ("STR_TIMESTAMPTZ", "app.orders.placed"),
        ("NAM_TEMPORAL_SUFFIX", "app.orders.placed"),
        ("STR_JSONB", "app.orders.payload"),
        ("STR_MONEY_TYPE", "app.orders.total_price"),
        ("NAM_BOOLEAN_PREFIX", "app.orders.paid"),
        ("STR_NO_CHAR_N", "app.orders.status"),
        ("STR_IMPLICIT_FK", "app.orders.seller_id"),
        ("NAM_INDEX_NAME", "app.orders_status_a"),
        ("STR_DUPLICATE_INDEX", "app.orders_status_b_idx"),
        ("STR_UNUSED_INDEX", "app.orders_status_a"),
        ("NAM_SNAKE_CASE", "public.TbCliente"),
        ("NAM_SNAKE_CASE", "public.TbCliente.NomeCliente"),
        ("NAM_NO_HUNGARIAN", "public.TbCliente"),
        ("STR_NO_PK", "public.TbCliente"),
        ("STR_PUBLIC_SCHEMA", "public.TbCliente"),
        ("LAY_DEPENDENCY_DIRECTION", "staging.stg_orders_enriched->staging.stg_orders"),
        ("LAY_PREFIX_MATCH", "marts.orders_summary"),
    }
    assert expected <= found, sorted(expected - found)
    assert not any("events_2026" in name for _, name in found)
    assert not any(rule == "STR_DUPLICATE_INDEX" and "customers" in name for rule, name in found)
    assert ev.rule_errors == {}


async def test_partitioned_table_fixes_are_valid_and_not_concurrent(conn: asyncpg.Connection) -> None:
    ev = evaluate(await _snapshot(conn), make_profile(LAYERED))
    fk_fix = next(f for f in ev.findings if f.rule_id == "STR_FK_NOT_INDEXED" and f.object_name == "app.events.customer_id")
    assert "CREATE INDEX CONCURRENTLY" not in fk_fix.fix_sql
    assert not any(f.rule_id == "STR_UNUSED_INDEX" and f.object_name == "app.events_created_idx" for f in ev.findings)
    admin = await asyncpg.connect(DSN, timeout=3)
    try:
        tx = admin.transaction()
        await tx.start()
        try:
            await admin.execute(fk_fix.fix_sql)  # BEGIN ... ROLLBACK: proves the statement is valid SQL
        finally:
            await tx.rollback()
    finally:
        await admin.close()


async def test_connection_is_read_only(conn: asyncpg.Connection) -> None:
    with pytest.raises(asyncpg.exceptions.ReadOnlySQLTransactionError):
        await conn.execute("CREATE TABLE app.should_fail (id int)")


async def test_phase2_sources_lineage_and_acl(conn: asyncpg.Connection) -> None:
    s = await _snapshot(conn)
    kinds = {(q.kind, q.name) for q in s.queries}
    assert ("view", "app.v_all_orders") in kinds
    assert ("function", "app.f_all_orders") in kinds
    assert ("function", "app.purge_orders") in kinds
    assert ("function", "app.f_atomic_purge") in kinds  # BEGIN ATOMIC body: prosrc is empty, sqlbody is used
    assert any(q.kind == "workload" and "lower(status)" in q.sql for q in s.queries)
    edges = {(d.source, d.target) for d in s.dependencies}
    assert ("app.v_cycle", "app.f_cycle") in edges
    assert ("app.f_cycle", "app.v_cycle") in edges
    assert any(g.object_fqn == "app.customers" and g.grantee == "PUBLIC" and "SELECT" in g.privileges for g in s.grants)
    assert any(r.superuser and r.can_login for r in s.roles)
    assert any(t.table_fqn == "app.orders" for t in s.table_stats)
    ev = evaluate(s, make_profile(LAYERED))
    found = {(f.rule_id, f.object_name) for f in ev.findings}
    assert ("QRY_SELECT_STAR", "app.f_all_orders") in found
    assert ("QRY_UPDATE_DELETE_NO_WHERE", "app.purge_orders") in found
    assert ("QRY_UPDATE_DELETE_NO_WHERE", "app.f_atomic_purge") in found
    assert ("QRY_UNPARSEABLE", "app.f_atomic_purge") not in found
    assert ("LAY_CYCLE", "cycle:app.f_cycle,app.v_cycle") in found
    assert ("SEC_PUBLIC_GRANT", "app.customers") in found
    assert any(r == "QRY_FUNCTION_ON_INDEXED_COLUMN" or r == "QRY_SELECT_STAR" for r, n in found if n.startswith("workload:"))
    assert ev.rule_errors == {}


async def test_workload_collection_can_be_disabled(conn: asyncpg.Connection) -> None:
    from sentinel.collectors.catalog import collect_snapshot

    s = await collect_snapshot(conn, schemas=["app"], workload_top_n=0)
    assert not any(q.kind == "workload" for q in s.queries)
    assert s.notes == ()


async def test_data_checks_report_counts_only(conn: asyncpg.Connection, tmp_path: Path) -> None:
    from dataclasses import replace

    from sentinel.collectors.data import collect_data_checks
    from sentinel.store import Store
    from sentinel.engine import record_audit
    from sentinel.report import write_report

    profile = make_profile(
        {
            **LAYERED,
            "data": {
                "enabled": True,
                "tables": ["app.customers", "app.orders"],
                "natural_keys": {"app.customers": ["name"]},
                "domains": {"app.customers.status": ["new"]},
            },
        }
    )
    s = await _snapshot(conn)
    checks, notes = await collect_data_checks(conn, s, profile.data)
    s = replace(s, data_checks=tuple(checks), notes=s.notes + tuple(notes))
    store = Store(":memory:")
    run_id = record_audit(store, profile, s)
    found = {(f.rule_id, f.object_name) for f in store.all_findings(run_id)}
    assert ("DAT_PII_DETECTED", "app.customers.note") in found
    assert ("DAT_DUPLICATE_NATURAL_KEY", "app.customers(name)") in found
    assert ("DAT_DOMAIN_VIOLATION", "app.customers.status") in found
    assert ("DAT_ORPHAN_ROWS", "app.orders.seller_id") in found
    report = write_report(store, run_id, "json", tmp_path)
    for blob in (s.to_json(), report.read_text(encoding="utf-8"), "\n".join(notes)):
        assert "joao.silva@example.com" not in blob
        assert "weird" not in blob


async def test_sentinel_queries_carry_the_marker_in_pg_stat_statements(conn: asyncpg.Connection) -> None:
    from sentinel.models import SENTINEL_MARKER

    await conn.fetchval("SELECT count(*) FROM app.orders")
    s = await _snapshot(conn)
    assert not any(q.kind == "workload" and SENTINEL_MARKER in q.sql for q in s.queries)
    admin = await asyncpg.connect(DSN, timeout=3)
    try:
        n = await admin.fetchval("SELECT count(*) FROM pg_stat_statements WHERE query LIKE $1", "%" + SENTINEL_MARKER + "%")
    finally:
        await admin.close()
    assert n > 0


async def test_documented_relationship_orphan_count() -> None:
    from sentinel.collectors.data import collect_data_checks

    try:
        admin = await asyncpg.connect(DSN, timeout=3)
    except (OSError, asyncpg.PostgresError) as exc:
        pytest.skip(f"PostgreSQL not available ({exc}); run: docker compose up -d --wait")
    try:
        if await admin.fetchval("SELECT current_database()") != "sentinel_test":
            pytest.skip("refusing to create schemas in a database not named sentinel_test")
        await admin.execute(
            "DROP SCHEMA IF EXISTS rel_tmp CASCADE; CREATE SCHEMA rel_tmp;"
            "CREATE TABLE rel_tmp.dim (id int PRIMARY KEY);"
            "CREATE TABLE rel_tmp.fato (id int PRIMARY KEY, id_dim int);"
            "INSERT INTO rel_tmp.dim VALUES (1),(2);"
            "INSERT INTO rel_tmp.fato VALUES (1,1),(2,2),(3,99),(4,NULL);"
        )
        profile = make_profile(
            {"relationships": [{"child": "rel_tmp.fato", "columns": ["id_dim"], "parent": "rel_tmp.dim", "parent_columns": ["id"]}]}
        )
        readonly = await connect_readonly(DSN, 5000)
        try:
            s = await collect_snapshot(readonly, schemas=["rel_tmp"])
            checks, notes = await collect_data_checks(readonly, s, profile.data, profile.relationships)
        finally:
            await readonly.close()
        assert notes == []
        [c] = checks
        assert (c.check, c.sampled_rows, c.violations) == ("rel_orphans", 3, 1)
    finally:
        await admin.execute("DROP SCHEMA IF EXISTS rel_tmp CASCADE")
        await admin.close()
