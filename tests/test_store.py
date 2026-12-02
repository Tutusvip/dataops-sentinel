from pathlib import Path
import threading

from factories import snap, table

from sentinel.models import Category, Finding, Severity
from sentinel.store import Store


def _f(rule: str, sev: Severity, obj: str, cat: Category = Category.STR) -> Finding:
    return Finding(rule, cat, sev, "table", obj, f"msg {obj}", "SELECT 1;")


def test_run_lifecycle_and_snapshot(tmp_path: Path) -> None:
    store = Store(tmp_path / "nested" / "s.db")
    run_id = store.create_run("abc")
    assert store.latest_run_id() is None
    s = snap(table("app.orders"))
    store.complete_run(
        run_id,
        s,
        {"open": 2},
        [_f("STR_NO_PK", Severity.HIGH, "app.a"), _f("STR_JSONB", Severity.LOW, "app.b")],
        [_f("NAM_SNAKE_CASE", Severity.LOW, "legacy.T", Category.NAM)],
    )
    run = store.get_run(run_id)
    assert run.status == "completed"
    assert run.database == "testdb"
    assert run.summary == {"open": 2}
    assert store.latest_run_id() == run_id
    assert store.get_snapshot(run_id) == s
    assert [f.status for f in store.all_findings(run_id, status="accepted")] == ["accepted"]


def test_query_findings_filters_sorts_and_paginates() -> None:
    store = Store(":memory:")
    run_id = store.create_run("h")
    findings = (
        [_f("STR_NO_PK", Severity.HIGH, f"app.t{i}") for i in range(5)]
        + [_f("STR_JSONB", Severity.LOW, "app.x_1")]
        + [_f("NAM_SNAKE_CASE", Severity.MEDIUM, "app.Odd", Category.NAM)]
    )
    store.complete_run(run_id, snap(), {}, findings, [])
    page, total = store.query_findings(run_id, limit=2)
    assert total == 7
    assert [f.severity for f in page] == ["HIGH", "HIGH"]
    page2, _ = store.query_findings(run_id, offset=2, limit=2)
    assert {f.id for f in page}.isdisjoint({f.id for f in page2})
    assert store.query_findings(run_id, min_severity=Severity.MEDIUM)[1] == 6
    assert store.query_findings(run_id, category="NAM")[1] == 1
    assert store.query_findings(run_id, object_like="x_1")[1] == 1
    assert store.query_findings(run_id, object_like="t_")[1] == 0  # "_" is literal, not a wildcard
    assert store.query_findings(run_id, status="accepted")[1] == 0
    assert store.all_findings(run_id)[-1].severity == "LOW"


def test_failed_run_and_missing_lookups() -> None:
    store = Store(":memory:")
    run_id = store.create_run("h")
    store.fail_run(run_id, "boom")
    assert store.get_run(run_id).status == "failed"
    assert store.get_run(run_id).error == "boom"
    assert store.latest_run_id() is None
    assert store.get_run(999) is None
    assert store.get_finding(999) is None
    assert store.get_snapshot(run_id) is None


def test_get_finding_and_tool_call_accounting() -> None:
    store = Store(":memory:")
    run_id = store.create_run("h")
    store.complete_run(run_id, snap(), {}, [_f("STR_NO_PK", Severity.HIGH, "app.a")], [])
    [stored] = store.all_findings(run_id)
    assert store.get_finding(stored.id) == stored
    assert stored.fingerprint == _f("STR_NO_PK", Severity.HIGH, "app.a").fingerprint
    store.log_tool_call("s1", "run_audit", 12.5, 100, False, False)
    store.log_tool_call("s1", "list_findings", 3.0, 400, True, False)
    assert store.count_tool_calls() == 2


def test_concurrent_tool_call_logging(tmp_path: Path) -> None:
    """Two threads each calling log_tool_call 200 times should result in 400 total."""
    store = Store(tmp_path / "concurrent.db")

    def log_calls(thread_id: int) -> None:
        for i in range(200):
            store.log_tool_call(f"s{thread_id}", "test_tool", 1.0, 10, False, False)

    t1 = threading.Thread(target=log_calls, args=(1,))
    t2 = threading.Thread(target=log_calls, args=(2,))
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    assert store.count_tool_calls() == 400


def test_query_findings_literal_percent_wildcard() -> None:
    """query_findings with object_like="%" should match nothing when no object contains a literal '%'."""
    store = Store(":memory:")
    run_id = store.create_run("h")
    # Create findings with object names that don't contain a literal "%"
    findings = [
        _f("STR_NO_PK", Severity.HIGH, "app.table1"),
        _f("STR_JSONB", Severity.LOW, "app.table2"),
        _f("NAM_SNAKE_CASE", Severity.MEDIUM, "app.percent100"),  # Contains the word "percent" but not the symbol "%"
    ]
    store.complete_run(run_id, snap(), {}, findings, [])

    # Searching for a literal "%" should match nothing since no object names contain "%"
    results, total = store.query_findings(run_id, object_like="%")
    assert total == 0
    assert results == []


def test_runs_are_scoped_by_target() -> None:
    store = Store(":memory:")
    a = store.create_run("h", "A")
    b = store.create_run("h", "B")
    for run_id in (a, b):
        store.complete_run(run_id, snap(table("app.orders")), {}, [], [])
    assert store.latest_run_id("A") == a
    assert store.latest_run_id("B") == b
    assert store.latest_run_id() == b
    assert store.latest_run_id("C") is None
    assert store.get_run(a).target == "A"


def test_old_store_file_without_target_column_is_migrated(tmp_path: Path) -> None:
    import sqlite3

    path = tmp_path / "old.db"
    db = sqlite3.connect(path)
    db.execute(
        "CREATE TABLE runs (id INTEGER PRIMARY KEY, started_at TEXT NOT NULL, finished_at TEXT, "
        "profile_hash TEXT NOT NULL, database TEXT, status TEXT NOT NULL, summary_json TEXT, "
        "snapshot_json TEXT, error TEXT)"
    )
    db.execute("INSERT INTO runs (started_at, profile_hash, status) VALUES ('t', 'h', 'completed')")
    db.commit()
    db.close()
    store = Store(path)
    assert store.get_run(1).target is None
    assert store.create_run("h", "A") == 2
    Store(path).close()  # second open must not re-run the ALTER


def test_store_on_unusable_path_raises_sentinel_error(tmp_path: Path) -> None:
    import pytest

    from sentinel.errors import SentinelError

    blocker = tmp_path / "file"
    blocker.write_text("x")
    with pytest.raises(SentinelError, match="cannot open store .*set store_path in sentinel.yaml"):
        Store(blocker / "sub" / "s.db")


def test_object_exact_does_not_match_name_prefixes() -> None:
    store = Store(":memory:")
    run_id = store.create_run("h")
    store.complete_run(
        run_id,
        snap(table("app.order")),
        {},
        [
            _f("STR_NO_PK", Severity.HIGH, "app.order"),
            _f("STR_JSONB", Severity.LOW, "app.order.col"),
            _f("STR_FK_NOT_INDEXED", Severity.LOW, "app.order->app.x"),
            _f("STR_X", Severity.LOW, "app.y->app.order"),
            _f("STR_NO_PK", Severity.HIGH, "app.orders"),
            _f("STR_JSONB", Severity.LOW, "app.orders.col"),
            _f("STR_Z", Severity.LOW, "app_order"),
        ],
        [],
    )
    _, total = store.query_findings(run_id, object_exact="app.order")
    assert total == 4


def test_previous_and_recent_runs_are_scoped_by_target() -> None:
    store = Store(":memory:")
    a1 = store.create_run("h", "A")
    store.complete_run(a1, snap(), {}, [], [])
    b1 = store.create_run("h", "B")
    store.complete_run(b1, snap(), {}, [], [])
    a2 = store.create_run("h", "A")
    store.complete_run(a2, snap(), {}, [], [])
    failed = store.create_run("h", "A")
    store.fail_run(failed, "x")
    assert store.previous_run_id(a2) == a1
    assert store.previous_run_id(a1) is None
    assert store.recent_run_ids("A", 5) == [a2, a1]
    assert store.recent_run_ids("B", 5) == [b1]


def test_diff_runs_by_fingerprint() -> None:
    store = Store(":memory:")
    old = store.create_run("h", "A")
    store.complete_run(old, snap(), {}, [_f("STR_NO_PK", Severity.HIGH, "app.a"), _f("STR_JSONB", Severity.LOW, "app.b")], [])
    new = store.create_run("h", "A")
    store.complete_run(new, snap(), {}, [_f("STR_NO_PK", Severity.HIGH, "app.a"), _f("STR_NO_PK", Severity.HIGH, "app.c")], [])
    diff = store.diff_runs(old, new)
    assert [f.object_name for f in diff.new] == ["app.c"]
    assert [f.object_name for f in diff.resolved] == ["app.b"]
    assert diff.persistent == 1


def test_recent_run_ids_can_be_bounded_by_a_run() -> None:
    store = Store(":memory:")
    ids = [store.create_run("h", "A") for _ in range(4)]
    for i in ids:
        store.complete_run(i, snap(), {}, [], [])
    assert store.recent_run_ids("A", 5) == ids[::-1]
    assert store.recent_run_ids("A", 5, up_to=ids[1]) == [ids[1], ids[0]]
    assert store.recent_run_ids("A", 1, up_to=ids[2]) == [ids[2]]


def test_diff_compares_only_categories_both_runs_audited() -> None:
    store = Store(":memory:")
    str_f, nam_f = _f("STR_NO_PK", Severity.HIGH, "app.a"), _f("NAM_SNAKE_CASE", Severity.LOW, "app.B", Category.NAM)
    full = store.create_run("h", "A")
    store.complete_run(full, snap(), {"categories": None}, [str_f, nam_f], [])
    partial = store.create_run("h", "A")
    store.complete_run(partial, snap(), {"categories": ["STR"]}, [str_f], [])
    diff = store.diff_runs(full, partial)
    assert diff.resolved == [] and diff.new == [] and diff.persistent == 1
    assert diff.compared_categories == ("STR",)
    other = store.create_run("h", "A")
    store.complete_run(other, snap(), {"categories": ["NAM"]}, [nam_f], [])
    assert store.diff_runs(partial, other).compared_categories == ()
    same = store.create_run("h", "A")
    store.complete_run(same, snap(), {"categories": ["STR"]}, [], [])
    both = store.diff_runs(partial, same)
    assert both.compared_categories is None and [f.object_name for f in both.resolved] == ["app.a"]
