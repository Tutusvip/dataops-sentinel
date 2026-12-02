from factories import make_profile, snap

from sentinel.issues.consolidate import build_drafts, issue_label
from sentinel.models import Category, Finding, Severity
from sentinel.store import Store


def _f(rule: str, sev: Severity, obj: str, fix: str | None = None) -> Finding:
    return Finding(rule, Category.STR, sev, "table", obj, f"problem on {obj}", fix)


def _runs(store: Store, *finding_lists, target: str = "abcdef1234567890") -> list[int]:
    ids = []
    for findings in finding_lists:
        run_id = store.create_run("h", target)
        store.complete_run(run_id, snap(), {"open": len(findings)}, list(findings), [])
        ids.append(run_id)
    return ids


def test_label_is_short_and_stable() -> None:
    assert issue_label("abcdef1234567890", "STR_NO_PK") == "sentinel-abcdef12-str_no_pk"
    assert issue_label(None, "STR_NO_PK") == "sentinel-local-str_no_pk"


def test_only_recurring_findings_above_min_severity_are_grouped_per_rule() -> None:
    store = Store(":memory:")
    first = [_f("STR_NO_PK", Severity.HIGH, "app.a"), _f("STR_JSONB", Severity.LOW, "app.b")]
    second = [
        _f("STR_NO_PK", Severity.HIGH, "app.a", "ALTER TABLE app.a ADD COLUMN id bigint;"),
        _f("STR_NO_PK", Severity.HIGH, "app.new"),
        _f("STR_JSONB", Severity.LOW, "app.b"),
    ]
    _, last = _runs(store, first, second)
    [draft] = build_drafts(store, last, make_profile(), "C:/reports/sentinel-run-2.md")
    assert draft.rule_id == "STR_NO_PK" and draft.object_count == 1
    assert draft.title == "[Sentinel] STR_NO_PK: 1 object(s) in testdb"
    assert "| app.a | HIGH | problem on app.a |" in draft.body
    assert "app.new" not in draft.body
    assert "Full report: C:/reports/sentinel-run-2.md" in draft.body
    assert "ALTER TABLE app.a ADD COLUMN id bigint;" in draft.body


def test_body_escapes_hostile_names_and_caps_objects() -> None:
    store = Store(":memory:")
    hostile = [_f("STR_NO_PK", Severity.HIGH, f"app.t{i}|x`<script>") for i in range(3)]
    _, last = _runs(store, hostile, hostile)
    profile = make_profile({"issues": {"max_objects": 2}})
    [draft] = build_drafts(store, last, profile, None)
    assert "<script>" not in draft.body and "&lt;script&gt;" in draft.body
    assert "app.t0\\|x'" in draft.body
    assert "... and 1 more" in draft.body


def test_min_runs_one_includes_new_findings() -> None:
    store = Store(":memory:")
    [only] = _runs(store, [_f("STR_NO_PK", Severity.HIGH, "app.a")])
    assert [d.rule_id for d in build_drafts(store, only, make_profile({"issues": {"min_runs": 1}}), None)] == ["STR_NO_PK"]


def test_esc_neutralizes_markdown_links_mentions_and_backslashes() -> None:
    from sentinel.issues.consolidate import _esc

    assert _esc(r"a\|b") == r"a\\\|b"
    assert _esc("[x](http://evil)") == r"\[x\](http://evil)"
    assert _esc("@team") == "@\u200bteam"


def test_title_is_capped_at_200_chars() -> None:
    store = Store(":memory:")
    long_rule = "R" * 300
    _, last = _runs(store, [_f(long_rule, Severity.HIGH, "app.a")], [_f(long_rule, Severity.HIGH, "app.a")])
    [draft] = build_drafts(store, last, make_profile(), None)
    assert len(draft.title) == 200 and draft.title.endswith("...")


def test_label_is_capped_at_50_chars() -> None:
    label = issue_label("abcdef1234567890", "X" * 40)
    assert len(label) == 50 and label.startswith("sentinel-abcdef12-x")
