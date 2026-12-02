"""Full reports written to disk so agents receive a path instead of thousands of tokens."""

from __future__ import annotations

import html
import json
import re
from dataclasses import asdict
from pathlib import Path

from sentinel.errors import SentinelError
from sentinel.models import Severity
from sentinel.store import RunInfo, Store, StoredFinding

FORMATS = ("md", "json", "html")


def _fence(text: str) -> str:
    """Return backtick fence one longer than the longest run of backticks in text (min 3)."""
    matches = re.findall(r"`+", text)
    length = max(len(m) for m in matches) + 1 if matches else 0
    return "`" * max(3, length)


def _code(text: str) -> str:
    """Return inline code span with proper backtick escaping and spacing."""
    # Collapse \r and \n to spaces
    text = re.sub(r"[\r\n]+", " ", text)
    # Handle empty text
    if not text:
        return "` `"
    # Find longest backtick run
    matches = re.findall(r"`+", text)
    longest = max((len(m) for m in matches), default=0)
    backticks = "`" * (longest + 1)
    # Add spaces if text starts or ends with backtick
    padding = " " if (text.startswith("`") or text.endswith("`")) else ""
    return f"{backticks}{padding}{text}{padding}{backticks}"


def _md_text(text: str) -> str:
    """Escape and normalize text for markdown: collapse newlines and escape HTML chars."""
    # Collapse \r and \n to single spaces
    text = re.sub(r"[\r\n]+", " ", text)
    # Escape HTML-like content
    text = text.replace("<", "&lt;").replace(">", "&gt;")
    return text


def write_report(store: Store, run_id: int, fmt: str, out_dir: Path) -> Path:
    if fmt not in FORMATS:
        raise SentinelError(f"unknown format '{fmt}'; use one of {', '.join(FORMATS)}")
    run = store.get_run(run_id)
    if run is None or run.status != "completed":
        raise SentinelError(f"run {run_id} not found or not completed")
    open_findings = store.all_findings(run_id, status="open")
    accepted = store.all_findings(run_id, status="accepted")
    render = {"md": render_markdown, "json": render_json, "html": render_html}[fmt]
    path = out_dir / f"sentinel-run-{run_id}.{fmt}"
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
        path.write_text(render(run, open_findings, accepted), encoding="utf-8")
    except OSError as exc:
        detail = str(exc).encode("ascii", "replace").decode()
        raise SentinelError(f"cannot write report to {path}: {detail}; set report_dir in sentinel.yaml") from exc
    return path


def render_markdown(run: RunInfo, open_findings: list[StoredFinding], accepted: list[StoredFinding]) -> str:
    summary = run.summary or {}
    db_code = _code(run.database or "")
    hash_code = _code(run.profile_hash)
    lines = [
        f"# DataOps Sentinel - run {run.id}",
        "",
        f"- Database: {db_code}",
        f"- Started: {run.started_at}",
        f"- Profile hash: {hash_code}",
        "",
        "## Summary",
        "",
        "| Severity | Open |",
        "|---|---|",
    ]
    lines += [f"| {sev} | {count} |" for sev, count in summary.get("by_severity", {}).items()]
    lines += ["", f"Accepted by exceptions: {len(accepted)}", "", "## Findings"]
    for sev in Severity:
        group = [f for f in open_findings if f.severity == sev.value]
        if not group:
            continue
        lines += ["", f"### {sev.value} ({len(group)})"]
        for f in group:
            rule_code = _code(f.rule_id)
            obj_code = _code(f.object_name)
            msg_text = _md_text(f.message)
            lines += ["", f"#### #{f.id} {rule_code} - {obj_code}", "", msg_text]
            if f.fix_sql:
                fence = _fence(f.fix_sql)
                lines += ["", f"{fence}sql", f.fix_sql, fence]
    if accepted:
        lines += ["", "## Accepted exceptions", ""]
        for f in accepted:
            rule_code = _code(f.rule_id)
            obj_code = _code(f.object_name)
            lines += [f"- {rule_code} - {obj_code}"]
    notes = summary.get("notes", [])
    if notes:
        lines += ["", "## Collector notes", ""]
        lines += [f"- {_md_text(n)}" for n in notes]
    return "\n".join(lines) + "\n"


def render_json(run: RunInfo, open_findings: list[StoredFinding], accepted: list[StoredFinding]) -> str:
    payload = {
        "run": asdict(run),
        "findings": [asdict(f) for f in open_findings],
        "accepted": [asdict(f) for f in accepted],
    }
    return json.dumps(payload, indent=2)


def render_html(run: RunInfo, open_findings: list[StoredFinding], accepted: list[StoredFinding]) -> str:
    def e(text: str) -> str:
        return html.escape(text, quote=True)

    rows = "\n".join(
        f"<tr class='{e(f.severity.lower())}'><td>{f.id}</td><td>{e(f.severity)}</td><td>{e(f.rule_id)}</td>"
        f"<td>{e(f.object_name)}</td><td>{e(f.message)}</td><td><pre>{e(f.fix_sql or '')}</pre></td></tr>"
        for f in open_findings
    )
    db_html = e(run.database or "")
    start_html = e(run.started_at)
    notes = (run.summary or {}).get("notes", [])
    notes_html = (
        "<h2>Collector notes</h2><ul>" + "".join(f"<li>{e(n)}</li>" for n in notes) + "</ul>" if notes else ""
    )
    findings_row = "<tr><td colspan='6'>No findings</td></tr>" if not open_findings else rows
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Sentinel run {run.id}</title>
<style>
body{{font-family:system-ui,sans-serif;margin:24px;color:#1f2328;background:#fff}}
table{{border-collapse:collapse;width:100%}}
td,th{{border:1px solid #d0d7de;padding:6px;vertical-align:top;text-align:left}}
pre{{margin:0;white-space:pre-wrap}}
.critical td:nth-child(2),.high td:nth-child(2){{color:#b42318;font-weight:600}}
</style></head><body>
<h1>DataOps Sentinel - run {run.id}</h1>
<p>Database <code>{db_html}</code>; started {start_html};
{len(open_findings)} open findings; {len(accepted)} accepted by exceptions.</p>
<table><thead><tr><th>#</th><th>Severity</th><th>Rule</th><th>Object</th><th>Message</th><th>Suggested fix</th></tr></thead>
<tbody>
{findings_row}
</tbody></table>
{notes_html}</body></html>
"""
