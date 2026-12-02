import json
import logging
from dataclasses import replace
from datetime import date

import pytest
from factories import col, make_profile, snap, table

from sentinel.engine import (
    check_sql,
    evaluate,
    parse_categories,
    parse_csv,
    parse_severity,
    record_audit,
    rule_rationale,
    summarize,
)
from sentinel.errors import SentinelError
from sentinel.log import JsonFormatter
from sentinel.models import Category, Severity
from sentinel.rules import REGISTRY
from sentinel.store import Store


def test_evaluate_applies_overrides_disables_sorts_and_filters() -> None:
    s = snap(table("public.TbCliente", col("NomeCliente"), pk=()))
    p = make_profile({"rules": {"STR_NO_PK": {"severity": "CRITICAL"}, "STR_PUBLIC_SCHEMA": {"enabled": False}}})
    ev = evaluate(s, p)
    by_key = {(f.rule_id, f.object_name): f for f in ev.findings}
    assert by_key[("STR_NO_PK", "public.TbCliente")].severity is Severity.CRITICAL
    assert not any(f.rule_id == "STR_PUBLIC_SCHEMA" for f in ev.findings)
    assert ev.findings[0].severity is Severity.CRITICAL
    ranks = [f.severity.rank for f in ev.findings]
    assert ranks == sorted(ranks)
    only_nam = evaluate(s, p, categories={Category.NAM})
    assert {f.category for f in only_nam.findings} == {Category.NAM}


def test_exceptions_accept_matching_findings_until_they_expire() -> None:
    s = snap(table("legacy.TbCliente", col("NomeCliente")))
    p = make_profile({"exceptions": [{"rule": "NAM_SNAKE_CASE", "object": "legacy.TbCliente", "reason": "ERP externo"}]})
    ev = evaluate(s, p)
    accepted = {f.object_name for f in ev.accepted if f.rule_id == "NAM_SNAKE_CASE"}
    assert accepted == {"legacy.TbCliente", "legacy.TbCliente.NomeCliente"}
    assert not any(f.rule_id == "NAM_SNAKE_CASE" for f in ev.findings)

    # expired exception leaves finding in ev.findings
    expired = make_profile({"exceptions": [{"rule": "*", "object": "legacy.*", "reason": "old", "expires": "2020-01-01"}]})
    ev_expired = evaluate(s, expired, today=date(2026, 10, 5))
    assert any(f.rule_id == "NAM_SNAKE_CASE" for f in ev_expired.findings)
    assert not any(f.rule_id == "NAM_SNAKE_CASE" for f in ev_expired.accepted)

    # exception with expires == today still accepts
    today_expires = make_profile({"exceptions": [{"rule": "*", "object": "legacy.*", "reason": "today", "expires": "2026-10-05"}]})
    ev_today = evaluate(s, today_expires, today=date(2026, 10, 5))
    assert any(f.object_name == "legacy.TbCliente" and f.rule_id == "NAM_SNAKE_CASE" for f in ev_today.accepted)

    # exception with future date accepts
    future_expires = make_profile({"exceptions": [{"rule": "*", "object": "legacy.*", "reason": "future", "expires": "2027-10-05"}]})
    ev_future = evaluate(s, future_expires, today=date(2026, 10, 5))
    assert any(f.object_name == "legacy.TbCliente" and f.rule_id == "NAM_SNAKE_CASE" for f in ev_future.accepted)


def test_a_broken_rule_is_isolated(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(snapshot, profile):
        raise RuntimeError("kaput")

    boom.__module__ = REGISTRY["STR_NO_PK"].check.__module__  # keep it a built-in as far as plugin scoping goes
    monkeypatch.setitem(REGISTRY, "STR_NO_PK", replace(REGISTRY["STR_NO_PK"], check=boom))
    ev = evaluate(snap(table("app.t", pk=())), make_profile())
    assert ev.rule_errors == {"STR_NO_PK": "RuntimeError: kaput"}
    assert ev.rules_run > 1


def test_custom_rules_run_and_can_be_disabled() -> None:
    data = {"custom_rules": [{"id": "ACME_PW", "description": "no passwords", "forbid_columns": ["password"]}]}
    s = snap(table("app.users", col("id", "int8"), col("password")))
    found = evaluate(s, make_profile(data)).findings
    assert any(f.rule_id == "ACME_PW" and f.category is Category.CUSTOM for f in found)
    data["rules"] = {"ACME_PW": {"enabled": False}}
    assert not any(f.rule_id == "ACME_PW" for f in evaluate(s, make_profile(data)).findings)
    assert rule_rationale("ACME_PW", make_profile(data)) == "no passwords"
    assert rule_rationale("STR_NO_PK", make_profile()).startswith("Tables without a primary key")
    assert rule_rationale("NOPE", make_profile()) == ""


def test_parse_helpers() -> None:
    assert parse_categories("nam, str") == {Category.NAM, Category.STR}
    assert parse_categories("") is None
    assert parse_categories(None) is None
    with pytest.raises(SentinelError, match="Unknown category FOO; valid: NAM, STR, LAY, QRY, DAT, SEC, OPS, ETL, CUSTOM"):
        parse_categories("foo")
    assert parse_severity("high") is Severity.HIGH
    assert parse_severity("") is None
    with pytest.raises(SentinelError, match="valid: CRITICAL, HIGH, MEDIUM, LOW, INFO"):
        parse_severity("urgent")
    assert parse_csv(" a, ,b") == ["a", "b"]
    assert parse_csv("") is None


def test_record_audit_persists_a_completed_run() -> None:
    store = Store(":memory:")
    run_id = record_audit(store, make_profile(), snap(table("public.TbCliente", pk=())))
    run = store.get_run(run_id)
    assert run.status == "completed"
    assert run.summary["open"] == store.query_findings(run_id)[1] > 0
    assert run.summary["by_severity"]["HIGH"] >= 1
    assert set(run.summary["by_severity"]) == {"CRITICAL", "HIGH", "MEDIUM", "LOW", "INFO"}


def test_summarize_shape() -> None:
    summary = summarize(evaluate(snap(table("app.orders")), make_profile()))
    assert set(summary) == {"open", "accepted", "by_severity", "by_category", "rules_run", "rule_errors", "notes"}


def test_json_log_formatter_includes_context() -> None:
    record = logging.LogRecord("sentinel.engine", logging.ERROR, __file__, 1, "rule_failed", None, None)
    record.ctx = {"rule_id": "X"}
    payload = json.loads(JsonFormatter().format(record))
    assert payload["msg"] == "rule_failed"
    assert payload["rule_id"] == "X"
    assert payload["level"] == "ERROR"


def test_custom_rule_exceptions_are_isolated(monkeypatch: pytest.MonkeyPatch) -> None:
    """Custom rule failures don't stop audit; built-in rules still run."""
    import sentinel.engine

    def boom(custom, snapshot, profile):
        raise RuntimeError("bad")

    monkeypatch.setattr(sentinel.engine, "check_custom", boom)
    data = {"custom_rules": [{"id": "ACME_PW", "description": "no passwords", "forbid_columns": ["password"]}]}
    # Use a table without primary key to trigger STR_NO_PK rule
    s = snap(table("app.users", col("id", "int8"), col("password"), pk=()))
    ev = evaluate(s, make_profile(data))

    # Custom rule error is recorded
    assert ev.rule_errors.get("ACME_PW") == "RuntimeError: bad"
    # But built-in rules still ran and found findings
    assert any(f.rule_id == "STR_NO_PK" for f in ev.findings)
    assert ev.rules_run > 1


def test_record_audit_persists_failed_run(monkeypatch: pytest.MonkeyPatch) -> None:
    """When complete_run fails, the run is marked as failed."""
    store = Store(":memory:")

    def fail_complete(*args, **kwargs):
        raise RuntimeError("db error")

    monkeypatch.setattr(store, "complete_run", fail_complete)

    with pytest.raises(RuntimeError, match="db error"):
        record_audit(store, make_profile(), snap(table("public.t")))

    # The run is in the store with failed status
    runs = store._db.execute("SELECT status, error FROM runs").fetchall()
    assert len(runs) == 1
    assert runs[0]["status"] == "failed"
    assert "RuntimeError: db error" in runs[0]["error"]


def test_record_audit_keeps_collector_notes() -> None:
    from dataclasses import replace as dc_replace

    store = Store(":memory:")
    snapshot = dc_replace(snap(table("app.orders")), notes=("pg_stat_statements not installed; workload rules skipped",))
    run_id = record_audit(store, make_profile(), snapshot)
    assert store.get_run(run_id).summary["notes"] == ["pg_stat_statements not installed; workload rules skipped"]


def test_check_sql_applies_profile_and_validates_input() -> None:
    results = check_sql("DELETE FROM app.orders", make_profile())
    assert [(s.value, i.rule_id) for s, i in results] == [("CRITICAL", "QRY_UPDATE_DELETE_NO_WHERE")]
    p = make_profile({"rules": {"QRY_SELECT_STAR": {"enabled": False}}})
    assert check_sql("SELECT * FROM app.orders", p) == []
    with pytest.raises(SentinelError, match="sql is empty"):
        check_sql("   ", make_profile())
    with pytest.raises(SentinelError, match="sql too large"):
        check_sql("SELECT 1 " + "x" * 100_001, make_profile())
