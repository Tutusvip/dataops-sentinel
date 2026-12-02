import re

import pytest
from factories import col, fk, idx, make_profile, snap, table

from sentinel.budget import estimate_tokens
from sentinel.engine import record_audit, rule_rationale
from sentinel.errors import SentinelError
from sentinel.formatting import (
    format_diff,
    format_explain,
    format_findings_page,
    format_object,
    format_profile,
    format_summary,
    resolve_object,
)
from sentinel.models import Category, Finding, Severity
from sentinel.store import Store


def _audited():
    s = snap(
        table("public.TbCliente", col("NomeCliente"), pk=()),
        table("app.orders", col("id", "int8"), col("customer_id", "int8"), comment="Orders"),
        table("app.customers"),
        table("other.orders"),
        indexes=[idx("app.orders", "orders_customer_id_idx", "customer_id")],
        fks=[fk("app.orders", ("customer_id",), "app.customers")],
    )
    store = Store(":memory:")
    return store, record_audit(store, make_profile(), s), s


def _page(store, run_id, cursor=None, limit=3, **filters):
    args = {"min_severity": None, "category": None, "object_like": None, **filters}
    return format_findings_page(store, run_id, limit=limit, cursor=cursor, max_tokens=4000, **args)


def test_summary_is_compact_and_points_to_the_next_step() -> None:
    store, run_id, _ = _audited()
    text = format_summary(store, run_id)
    assert text.startswith(f"run {run_id}; db testdb;")
    assert "severity: CRITICAL=0 HIGH=" in text
    assert "top:" in text
    assert "next: list_findings" in text
    assert estimate_tokens(text) <= 600
    assert text.isascii()


def test_findings_page_cursor_walk_covers_everything_once() -> None:
    store, run_id, _ = _audited()
    total = store.query_findings(run_id)[1]
    seen: list[int] = []
    cursor = None
    while True:
        text = _page(store, run_id, cursor)
        seen += [int(line.split("|")[0]) for line in text.splitlines()[2:] if line[:1].isdigit()]
        match = re.search(r"next_cursor: (\S+)", text)
        if not match:
            break
        cursor = match.group(1)
    assert len(seen) == total == len(set(seen))


def test_findings_page_filters_and_empty_results() -> None:
    store, run_id, _ = _audited()
    text = _page(store, run_id, min_severity=Severity.HIGH)
    assert all(row.split("|")[1] in ("CRITICAL", "HIGH") for row in text.splitlines()[2:] if row[:1].isdigit())
    assert _page(store, run_id, object_like="nope") == f"run {run_id}: no findings match the filters"


def test_explain_includes_rationale_and_fix() -> None:
    store, run_id, _ = _audited()
    [finding] = [f for f in store.all_findings(run_id) if f.rule_id == "STR_NO_PK"]
    text = format_explain(finding, rule_rationale(finding.rule_id, make_profile()))
    assert text.startswith(f"finding {finding.id}: HIGH STR_NO_PK on table public.TbCliente")
    assert "why: Tables without a primary key" in text
    assert "ADD COLUMN id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY" in text
    assert estimate_tokens(text) <= 800


def test_object_resolution_and_description() -> None:
    store, run_id, s = _audited()
    assert resolve_object(s, "customers").fqn == "app.customers"
    with pytest.raises(SentinelError, match="ambiguous: app.orders, other.orders"):
        resolve_object(s, "orders")
    with pytest.raises(SentinelError, match="did you mean app.customers"):
        resolve_object(s, "app.custmers")
    text = format_object(s, "app.orders", store, run_id, make_profile())
    assert text.startswith("app.orders; table; layer -;")
    assert "customer_id -> app.customers(id)" in text
    assert "orders_customer_id_idx(customer_id)" in text
    assert 'list_findings(run_id=1, object="app.orders")' in text


def test_profile_text_lists_layers_and_budgets() -> None:
    text = format_profile(make_profile())
    assert "layers: staging[*:stg_] reads sources" in text
    assert "max_response_tokens=4000" in text
    assert "disabled: LAY_ORPHAN" in text


def test_describe_counts_only_the_exact_object() -> None:
    from factories import snap, table

    from sentinel.models import Category, Finding, Severity

    s = snap(table("app.order"), table("app.orders"))
    store = Store(":memory:")
    run_id = store.create_run("h")
    findings = [
        Finding("STR_NO_PK", Category.STR, Severity.HIGH, "table", "app.order", "m"),
        Finding("STR_NO_PK", Category.STR, Severity.HIGH, "table", "app.orders", "m"),
        Finding("STR_JSONB", Category.STR, Severity.LOW, "column", "app.orders.col", "m"),
    ]
    store.complete_run(run_id, s, {}, findings, [])
    assert "open findings: 1 ->" in format_object(s, "app.order", store, run_id, make_profile())


def test_summary_shows_collector_notes() -> None:
    from dataclasses import replace as dc_replace

    store = Store(":memory:")
    snapshot = dc_replace(snap(table("app.orders")), notes=("pg_stat_statements not installed; workload rules skipped",))
    run_id = record_audit(store, make_profile(), snapshot)
    assert "notes: pg_stat_statements not installed; workload rules skipped" in format_summary(store, run_id)


def test_summary_notes_are_grouped_and_bounded() -> None:
    from dataclasses import replace as dc_replace

    notes = tuple(f"sample skipped for app.t{i} (InsufficientPrivilegeError)" for i in range(300))
    notes += tuple(f"other note number {i}" for i in range(50))
    store = Store(":memory:")
    run_id = record_audit(store, make_profile(), dc_replace(snap(table("app.orders")), notes=notes))
    text = format_summary(store, run_id)
    assert "notes: sample skipped for 300 tables (InsufficientPrivilegeError)" in text
    assert text.count("\nnotes: ") == 4
    assert "notes: +48 more (see export_report)" in text
    assert "next:" in text
    assert estimate_tokens(text) <= 600, estimate_tokens(text)


def _finding(rule: str, sev: str, obj: str) -> Finding:
    return Finding(rule, Category.STR, Severity(sev), "table", obj, "msg", None)


def test_format_diff() -> None:
    store = Store(":memory:")
    old = store.create_run("h", "A")
    store.complete_run(old, snap(), {}, [_finding("STR_JSONB", "LOW", "app.b")], [])
    new = store.create_run("h", "A")
    store.complete_run(new, snap(), {}, [_finding("STR_NO_PK", "HIGH", "app.c")], [])
    text = format_diff(store.diff_runs(old, new))
    assert text.splitlines()[0] == f"runs {old} -> {new}: 1 new; 1 resolved; 0 persistent"
    assert "new (top 1 of 1):" in text and "|HIGH|STR_NO_PK|app.c|" in text
    assert "resolved (top 1 of 1):" in text and "LOW|STR_JSONB|app.b" in text
    same = format_diff(store.diff_runs(new, new))
    assert "new: none" in same and "resolved: none" in same


def test_record_audit_stores_categories_and_diff_notes_partial_runs() -> None:
    store = Store(":memory:")
    profile = make_profile()
    s = snap(table("public.TbCliente", col("NomeCliente"), pk=()))
    full = record_audit(store, profile, s)
    partial = record_audit(store, profile, s, categories={Category.STR})
    assert store.get_run(full).summary["categories"] is None
    assert store.get_run(partial).summary["categories"] == ["STR"]
    text = format_diff(store.diff_runs(full, partial))
    assert "note: compared only categories STR (runs audited different categories)" in text
    assert "note:" not in format_diff(store.diff_runs(full, record_audit(store, profile, s)))


def test_format_etl_object_errors_and_job_listing() -> None:
    import pytest
    from etl_fixtures import LAYERED, PENTAHO

    from sentinel.errors import SentinelError
    from sentinel.etl import etl_only_snapshot
    from sentinel.formatting import format_etl_object

    project = etl_only_snapshot(PENTAHO, make_profile(LAYERED)).etl
    with pytest.raises(SentinelError, match="did you mean etl:JOBS/CARGA.kjb"):
        format_etl_object(project, "JOBS/CARGA.kj")
    assert "TRUSTED Fin -> RAW Fin [success]" in format_etl_object(project, "JOBS/CARGA.kjb")


def test_etl_only_note_survives_summary_cap_and_description_is_capped() -> None:
    from dataclasses import replace

    from etl_fixtures import LAYERED, PENTAHO

    from sentinel.engine import record_audit
    from sentinel.etl import etl_only_snapshot
    from sentinel.etl.model import EtlStatement, EtlStep
    from sentinel.formatting import format_etl_object, format_summary

    p = make_profile(LAYERED)
    s = etl_only_snapshot(PENTAHO, p)
    s = replace(s, notes=s.notes[:1] + tuple(f"extra note {i}" for i in range(6)))
    store = Store(":memory:")
    run = record_audit(store, p, s, categories=None, target="t")
    assert "ETL-only audit: database cross-checks skipped" in format_summary(store, run)

    unit = s.etl.units[0]
    big = replace(
        unit,
        steps=tuple(EtlStep(f"s{i}", "Dummy", True, True) for i in range(50)),
        statements=tuple(EtlStatement("SELECT 1", f"o{i}", "source") for i in range(50)),
    )
    out = format_etl_object(replace(s.etl, units=(big,)), unit.path.replace("/", chr(92)))
    assert out.count("... and 10 more") == 2


def test_format_etl_object_caps_all_listings() -> None:
    from etl_fixtures import LAYERED, PENTAHO

    from sentinel.etl import etl_only_snapshot
    from sentinel.etl.model import EtlConnection, EtlWrite
    from sentinel.formatting import format_etl_object

    from dataclasses import replace

    project = etl_only_snapshot(PENTAHO, make_profile(LAYERED)).etl
    unit = project.units[0]
    conn = EtlConnection("c", "POSTGRESQL", "h", "d", False, False)
    big = replace(
        unit,
        connections=tuple(conn for _ in range(45)),
        writes=tuple(EtlWrite(f"t.t{i}", "insert", f"s{i}") for i in range(45)),
    )
    out = format_etl_object(replace(project, units=(big,)), unit.path)
    assert out.count("... and 5 more") == 2
