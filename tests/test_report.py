import json
from pathlib import Path

import pytest
from factories import snap, table

from sentinel.errors import SentinelError
from sentinel.models import Category, Finding, Severity
from sentinel.report import write_report, _code
from sentinel.store import Store


def test_code_uses_longest_backtick_run() -> None:
    """Verify _code uses longest backtick run, not first."""
    assert _code("a`b``c") == "```a`b``c```"


def test_code_collapses_newlines() -> None:
    """Verify _code collapses newlines to spaces."""
    assert _code("line1\nline2") == "`line1 line2`"
    assert _code("line1\r\nline2") == "`line1 line2`"


def test_code_handles_empty_text() -> None:
    """Verify _code returns backtick-space-backtick for empty text."""
    assert _code("") == "` `"


def _store() -> tuple[Store, int]:
    store = Store(":memory:")
    run_id = store.create_run("h")
    store.complete_run(
        run_id,
        snap(table("app.orders")),
        {"open": 2, "accepted": 1, "by_severity": {"CRITICAL": 0, "HIGH": 1, "MEDIUM": 0, "LOW": 1, "INFO": 0}},
        [
            Finding("STR_NO_PK", Category.STR, Severity.HIGH, "table", "app.a", "no pk <b>", "ALTER TABLE app.a ...;"),
            Finding("STR_JSONB", Category.STR, Severity.LOW, "column", "app.b.c", "json", None),
        ],
        [Finding("NAM_SNAKE_CASE", Category.NAM, Severity.MEDIUM, "table", "legacy.T", "not snake")],
    )
    return store, run_id


def test_markdown_report(tmp_path: Path) -> None:
    store, run_id = _store()
    path = write_report(store, run_id, "md", tmp_path / "out")
    assert path == tmp_path / "out" / f"sentinel-run-{run_id}.md"
    text = path.read_text(encoding="utf-8")
    assert "### HIGH (1)" in text
    assert "```sql\nALTER TABLE app.a ...;\n```" in text
    assert "## Accepted exceptions" in text
    assert "`legacy.T`" in text


def test_json_report_is_machine_readable(tmp_path: Path) -> None:
    store, run_id = _store()
    data = json.loads(write_report(store, run_id, "json", tmp_path).read_text(encoding="utf-8"))
    assert data["run"]["id"] == run_id
    assert [f["rule_id"] for f in data["findings"]] == ["STR_NO_PK", "STR_JSONB"]
    assert len(data["accepted"]) == 1


def test_html_report_escapes_content(tmp_path: Path) -> None:
    store, run_id = _store()
    text = write_report(store, run_id, "html", tmp_path).read_text(encoding="utf-8")
    assert "no pk &lt;b&gt;" in text
    assert "<b>" not in text.replace("<body>", "")


def test_unknown_format_and_unknown_run_are_rejected(tmp_path: Path) -> None:
    store, run_id = _store()
    with pytest.raises(SentinelError, match="use one of md, json, html"):
        write_report(store, run_id, "pdf", tmp_path)
    with pytest.raises(SentinelError, match="run 99 not found"):
        write_report(store, 99, "md", tmp_path)


def test_markdown_sql_with_backticks_stays_in_one_fence(tmp_path: Path) -> None:
    """Verify that fix_sql with backticks is properly fenced."""
    store = Store(":memory:")
    run_id = store.create_run("h")
    store.complete_run(
        run_id,
        snap(table("app.orders")),
        {"open": 1, "accepted": 0, "by_severity": {"CRITICAL": 0, "HIGH": 1, "MEDIUM": 0, "LOW": 0, "INFO": 0}},
        [
            Finding("STR_TEST", Category.STR, Severity.HIGH, "table", "app.t", "msg", "SELECT `col` FROM ```data```"),
        ],
        [],
    )
    text = write_report(store, run_id, "md", tmp_path).read_text(encoding="utf-8")
    # The fence should be 4 backticks (one longer than the 3 in the SQL)
    assert "````sql" in text
    assert "SELECT `col` FROM ```data```" in text


def test_markdown_object_name_with_backtick_renders_as_valid_code_span(tmp_path: Path) -> None:
    """Verify that object_name with backticks renders as valid markdown code."""
    store = Store(":memory:")
    run_id = store.create_run("h")
    store.complete_run(
        run_id,
        snap(table("app.orders")),
        {"open": 1, "accepted": 0, "by_severity": {"CRITICAL": 0, "HIGH": 1, "MEDIUM": 0, "LOW": 0, "INFO": 0}},
        [
            Finding("STR_TEST", Category.STR, Severity.HIGH, "table", "we`ird", "msg", None),
        ],
        [],
    )
    text = write_report(store, run_id, "md", tmp_path).read_text(encoding="utf-8")
    # Should use double backticks: ``we`ird``
    assert "``we`ird``" in text


def test_markdown_message_with_newlines_and_html_escapes_safely(tmp_path: Path) -> None:
    """Verify that message newlines are collapsed and HTML chars are escaped."""
    store = Store(":memory:")
    run_id = store.create_run("h")
    store.complete_run(
        run_id,
        snap(table("app.orders")),
        {"open": 1, "accepted": 0, "by_severity": {"CRITICAL": 0, "HIGH": 1, "MEDIUM": 0, "LOW": 0, "INFO": 0}},
        [
            Finding("STR_TEST", Category.STR, Severity.HIGH, "table", "app.t", "line1\n# injected <script>", None),
        ],
        [],
    )
    text = write_report(store, run_id, "md", tmp_path).read_text(encoding="utf-8")
    # Newline collapsed to space, HTML chars escaped
    assert "line1 # injected &lt;script&gt;" in text
    # No raw <script> tag in findings section
    assert text.count("<script>") == 0


def test_html_report_with_dangerous_content_escapes_safely(tmp_path: Path) -> None:
    """Verify that HTML report escapes HTML tags and quotes properly."""
    store = Store(":memory:")
    run_id = store.create_run("h")
    store.complete_run(
        run_id,
        snap(table("app.orders")),
        {"open": 1, "accepted": 0, "by_severity": {"CRITICAL": 0, "HIGH": 1, "MEDIUM": 0, "LOW": 0, "INFO": 0}},
        [
            Finding("STR_TEST", Category.STR, Severity.HIGH, "table", "app.<script>x</script>", "msg", "' onmouseover='x"),
        ],
        [],
    )
    text = write_report(store, run_id, "html", tmp_path).read_text(encoding="utf-8")
    # No raw script tag
    assert "<script>" not in text.replace("<title>", "").replace("</title>", "")
    # Quote should be escaped
    assert "&#x27;" in text or "&#39;" in text


def test_report_with_zero_open_findings_is_valid(tmp_path: Path) -> None:
    """Verify that reports with zero open findings are still valid."""
    store = Store(":memory:")
    run_id = store.create_run("h")
    store.complete_run(
        run_id,
        snap(table("app.orders")),
        {"open": 0, "accepted": 1, "by_severity": {"CRITICAL": 0, "HIGH": 0, "MEDIUM": 0, "LOW": 0, "INFO": 0}},
        [],
        [Finding("NAM_TEST", Category.NAM, Severity.MEDIUM, "table", "app.t", "msg")],
    )

    # Test markdown
    md_path = write_report(store, run_id, "md", tmp_path / "md")
    md_text = md_path.read_text(encoding="utf-8")
    assert "## Findings" in md_text  # Should have findings section even if empty
    assert "## Accepted exceptions" in md_text

    # Test JSON
    json_path = write_report(store, run_id, "json", tmp_path / "json")
    json_data = json.loads(json_path.read_text(encoding="utf-8"))
    assert json_data["findings"] == []
    assert len(json_data["accepted"]) == 1

    # Test HTML
    html_path = write_report(store, run_id, "html", tmp_path / "html")
    html_text = html_path.read_text(encoding="utf-8")
    assert "0 open findings" in html_text
    assert "<table>" in html_text


def _store_with_notes() -> tuple[Store, int]:
    store = Store(":memory:")
    run_id = store.create_run("h")
    store.complete_run(
        run_id,
        snap(table("app.orders")),
        {"open": 0, "accepted": 0, "by_severity": {}, "notes": ["sample skipped for app.t (X)", "a <b> note"]},
        [],
        [],
    )
    return store, run_id


def test_reports_include_all_collector_notes(tmp_path: Path) -> None:
    store, run_id = _store_with_notes()
    md = write_report(store, run_id, "md", tmp_path).read_text(encoding="utf-8")
    assert "## Collector notes" in md and "- sample skipped for app.t (X)" in md
    data = json.loads(write_report(store, run_id, "json", tmp_path).read_text(encoding="utf-8"))
    assert data["run"]["summary"]["notes"] == ["sample skipped for app.t (X)", "a <b> note"]
    html_text = write_report(store, run_id, "html", tmp_path).read_text(encoding="utf-8")
    assert "<ul><li>sample skipped for app.t (X)</li><li>a &lt;b&gt; note</li></ul>" in html_text
