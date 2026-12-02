"""Compact ASCII renderings shared by the MCP tools and the CLI (token-frugal by design)."""

from __future__ import annotations

import difflib
import re
from pathlib import Path

from sentinel.budget import TRUNCATION_NOTE, TRUNCATION_NOTE_ANALYSIS, cell, decode_cursor, fit_rows
from sentinel.errors import SentinelError
from sentinel.etl.model import EtlProject
from sentinel.models import Severity, Snapshot, Table
from sentinel.profile.schema import Profile
from sentinel.rules.base import REGISTRY, builtin_rules
from sentinel.rules.layers import layer_of
from sentinel.sql.analysis import Issue
from sentinel.store import RunDiff, Store, StoredFinding

FINDING_HEADER = ("id", "sev", "rule", "object", "message")
TOP_N = 5


def _finding_row(f: StoredFinding) -> list[object]:
    return [f.id, f.severity, f.rule_id, f.object_name, f.message]


def _row_lines(findings: list[StoredFinding]) -> list[str]:
    return ["|".join(cell(v) for v in _finding_row(f)) for f in findings]


MAX_NOTE_LINES = 3
_SKIPPED_NOTE = re.compile(r"^(?P<probe>.+?) skipped for (?P<obj>\S+) \((?P<cls>\w+)\)$")


def group_notes(notes: list[str]) -> list[str]:
    """Collapse per-table collector notes ("<probe> skipped for <fqn> (<Class>)") into one line per probe and error class."""
    groups: dict[tuple[str, str], list[str]] = {}
    for n in notes:
        m = _SKIPPED_NOTE.match(n)
        key = (m["probe"], m["cls"]) if m else (n, "")
        groups.setdefault(key, []).append(n)
    out: list[str] = []
    for (probe, cls), members in groups.items():
        if cls and len(members) > 1:
            out.append(f"{probe} skipped for {len(members)} tables ({cls})")
        else:
            out.append(members[0])
    return out


def format_summary(store: Store, run_id: int, export_hint: bool = True) -> str:
    run = store.get_run(run_id)
    if run is None or run.summary is None:
        raise SentinelError(f"run {run_id} not found or not completed")
    s = run.summary
    severities = " ".join(f"{k}={v}" for k, v in s["by_severity"].items())
    categories = " ".join(f"{k}={v}" for k, v in s["by_category"].items()) or "none"
    lines = [
        f"run {run.id}; db {run.database}; {s['open']} open findings; {s['accepted']} accepted by exceptions",
        f"severity: {severities}",
        f"category: {categories}",
    ]
    top, _ = store.query_findings(run_id, limit=TOP_N)
    if top:
        lines += ["top:", "|".join(FINDING_HEADER), *_row_lines(top)]
    if s["rule_errors"]:
        lines.append("rule_errors: " + "; ".join(cell(f"{k}: {v}") for k, v in s["rule_errors"].items()))
    grouped = group_notes(list(s.get("notes", [])))
    lines += [f"notes: {cell(n)}" for n in grouped[:MAX_NOTE_LINES]]
    if len(grouped) > MAX_NOTE_LINES:
        lines.append(f"notes: +{len(grouped) - MAX_NOTE_LINES} more" + (" (see export_report)" if export_hint else ""))
    tail = f" or export_report(run_id={run.id})" if export_hint else ""
    lines.append(f"next: list_findings(run_id={run.id}, min_severity=HIGH){tail}")
    return "\n".join(lines)


def format_findings_page(
    store: Store,
    run_id: int,
    *,
    min_severity: Severity | None,
    category: str | None,
    object_like: str | None,
    limit: int,
    cursor: str | None,
    max_tokens: int,
    export_hint: bool = True,
) -> str:
    offset = decode_cursor(cursor)
    rows, total = store.query_findings(
        run_id,
        min_severity=min_severity,
        category=category,
        object_like=object_like,
        offset=offset,
        limit=limit,
    )
    if total == 0:
        return f"run {run_id}: no findings match the filters"
    if not rows:
        return f"run {run_id}: no findings at offset {offset} (total {total})"
    preamble = f"run {run_id}; {total} findings match; showing from #{offset + 1}"
    return fit_rows(
        preamble,
        FINDING_HEADER,
        [_finding_row(f) for f in rows],
        max_tokens=max_tokens,
        total=total,
        offset=offset,
        note=TRUNCATION_NOTE if export_hint else TRUNCATION_NOTE_ANALYSIS,
    ).text


def format_explain(f: StoredFinding, rationale: str) -> str:
    lines = [
        f"finding {f.id}: {f.severity} {f.rule_id} on {f.object_type} {f.object_name}",
        f"problem: {f.message}",
    ]
    if rationale:
        lines.append(f"why: {rationale}")
    if f.status == "accepted":
        lines.append("status: accepted by a profile exception")
    if f.fix_sql:
        lines += ["suggested fix (review before applying; Sentinel never changes the database):", f.fix_sql]
    else:
        lines.append("suggested fix: none generated; needs a human decision")
    return "\n".join(lines)


def resolve_object(snap: Snapshot, name: str) -> Table:
    found = snap.table(name)
    if found is not None:
        return found
    matches = [t for t in snap.tables if t.name == name]
    if len(matches) == 1:
        return matches[0]
    if matches:
        raise SentinelError(f"'{name}' is ambiguous: {', '.join(t.fqn for t in matches)}; use schema.name")
    close = difflib.get_close_matches(name, [t.fqn for t in snap.tables] + [t.name for t in snap.tables], n=3)
    hint = f"; did you mean {', '.join(close)}?" if close else ""
    raise SentinelError(f"object '{name}' not found in the run snapshot{hint}")


def _one_line(sql: str, width: int = 80) -> str:
    text = " ".join(sql.split())
    return text if len(text) <= width else text[: width - 3] + "..."


def _listing(label: str, rows: list[str], cap: int = 0) -> str:
    if cap and len(rows) > cap:
        rows = [*rows[:cap], f"... and {len(rows) - cap} more"]
    return f"{label}: {'; '.join(rows) or '-'}"


def format_organize_plan(project: EtlProject, profile: Profile) -> str:
    """Dry-run organize plan (never applies; applying is CLI only)."""
    from sentinel.etl.organize.format import format_plan
    from sentinel.etl.organize.plan import build_plan

    plan = build_plan(Path(project.root), profile)
    return "\n".join(
        [
            "etl:organize; read-only plan, nothing was changed",
            format_plan(plan, 40, 60),
            "apply is CLI only: sentinel etl organize <folder> --apply --plan-hash <hash>",
        ]
    )


def format_etl_object(project: EtlProject, path: str) -> str:
    path = path.replace(chr(92), "/")
    unit, job = project.unit(path), project.job(path)
    if unit is None and job is None:
        known = [u.path for u in project.units] + [j.path for j in project.jobs]
        close = difflib.get_close_matches(path, known, n=3, cutoff=0.4)
        hint = f"; did you mean {', '.join('etl:' + c for c in close)}?" if close else ""
        raise SentinelError(f"ETL file '{path}' not found in the run snapshot{hint}")
    job_text = ""
    if job is not None:
        lines = [
            f"etl:{job.path}; {'airflow_dag' if job.kind == 'airflow' else 'pentaho_job'}; layer {job.folder_layer or '-'}",
            f"description: {cell(job.description) or '-'}",
            _listing("entries (name|type|path)", ["|".join(cell(v) for v in (e.name, e.type, e.resolved_path or "NOT FOUND")) for e in job.entries], 40),
            _listing(
                "hops (from -> to [condition])",
                [f"{cell(h.source)} -> {cell(h.target)} [{h.condition}{'' if h.enabled else ', disabled'}]" for h in job.hops],
                40,
            ),
            f"logging: {'yes' if job.has_logging else 'no'}",
        ]
        job_text = "\n".join(lines)
        if unit is None:
            return job_text
    assert unit is not None
    lines = [
        f"etl:{unit.path}; {unit.kind}; layer {unit.folder_layer or '-'}",
        f"description: {cell(unit.description) or '-'}",
        _listing(
            "connections (name|kind|host|stored password)",
            ["|".join(cell(v) for v in (c.name, c.kind, c.host, "yes" if c.has_stored_password else "no")) for c in unit.connections],
            40,
        ),
        _listing("steps (name|type|connected)", ["|".join((cell(s.name), cell(s.type), "yes" if s.connected else "no")) for s in unit.steps], 40),
        _listing("reads", list(unit.reads), 40),
        _listing("writes (table|mode|step)", ["|".join(cell(v) for v in (w.table, w.mode, w.origin)) for w in unit.writes], 40),
        _listing("defines", list(unit.defines), 40),
        _listing("statements", [f"{cell(st.origin)}: {cell(_one_line(st.sql))}" for st in unit.statements], 40),
    ]
    text = "\n".join(lines)
    return f"{job_text}\n{text}" if job_text else text


def format_object(snap: Snapshot, name: str, store: Store, run_id: int, profile: Profile, allow_organize: bool = True) -> str:
    if name.startswith("etl:"):
        if snap.etl is None:
            raise SentinelError("this audit has no ETL; set etl.root and run run_audit again")
        target = name.removeprefix("etl:")
        if target.strip().lower() == "organize":
            if not allow_organize:
                raise SentinelError("the rename plan is not available in analysis-only mode; use the CLI: sentinel etl organize")
            return format_organize_plan(snap.etl, profile)
        return format_etl_object(snap.etl, target)
    t = resolve_object(snap, name)
    layer = layer_of(t.schema, t.name, profile.layers)
    lines = [
        f"{t.fqn}; {t.kind}; layer {layer.name if layer else '-'}; ~{t.row_estimate} rows; comment: {cell(t.comment) or '-'}",
        "columns (name|type|null|default):",
    ]
    for c in t.columns:
        default = c.default or ("identity" if c.is_identity else "")
        lines.append("|".join(cell(v) for v in (c.name, c.data_type, "yes" if c.nullable else "no", default)))
    indexes = []
    for i in snap.indexes:
        if i.table_fqn == t.fqn:
            flags = " pk" if i.is_primary else (" unique" if i.is_unique else "")
            flags += " partial" if i.is_partial else ""
            indexes.append(f"{i.name}({','.join(i.columns) or 'expr'}){flags}")
    fks = [
        f"{','.join(f.columns)} -> {f.ref_fqn}({','.join(f.ref_columns)})"
        for f in snap.foreign_keys
        if f.table_fqn == t.fqn
    ]
    rels = [
        f"{','.join(r.columns)} -> {r.parent}({','.join(r.parent_columns)})"
        for r in profile.relationships
        if r.child == t.fqn
    ] + [
        f"{r.child}({','.join(r.columns)}) -> here({','.join(r.parent_columns)})"
        for r in profile.relationships
        if r.parent == t.fqn
    ]
    reads = sorted(d.target for d in snap.dependencies if d.source == t.fqn)
    read_by = sorted(d.source for d in snap.dependencies if d.target == t.fqn)
    lines += [
        f"primary key: {','.join(t.primary_key) or '-'}",
        f"indexes: {'; '.join(indexes) or '-'}",
        f"foreign keys: {'; '.join(fks) or '-'}",
    ] + ([f"documented relationships: {'; '.join(rels)}"] if rels else []) + [
        f"reads: {', '.join(reads) or '-'}; read by: {', '.join(read_by) or '-'}",
    ]
    _, open_count = store.query_findings(run_id, object_exact=t.fqn, limit=1)
    lines.append(f'open findings: {open_count} -> list_findings(run_id={run_id}, object="{t.fqn}")')
    return "\n".join(lines)


def format_profile(profile: Profile) -> str:
    layers = "; ".join(
        f"{layer.name}[{layer.db_schema or '*'}:{'/'.join(layer.prefix) or '*'}] "
        f"reads {','.join(layer.reads_from) or 'sources'}"
        for layer in profile.layers
    )
    disabled = sorted(rule_id for rule_id, cfg in profile.rules.items() if not cfg.enabled)
    overrides = sorted(f"{rule_id}={cfg.severity}" for rule_id, cfg in profile.rules.items() if cfg.severity)
    custom = ", ".join(r.id for r in profile.custom_rules) or "-"
    modules = {spec.check.__module__ for spec in REGISTRY.values()}
    idle = [p for p in profile.plugins if not any(m == p or m.startswith(p + ".") for m in modules)]
    conv = profile.conventions
    conventions: list[str] = []
    if conv.view_prefix or conv.concepts:
        concepts = " ".join(f"{n}={c.prefix}" for n, c in conv.concepts.items() if c.prefix) or "-"
        conventions = [
            f"conventions: layers {','.join(conv.applies_to_layers) or '-'}; views {conv.view_prefix or '-'}; "
            f"concepts {concepts}; sources {','.join(src.name for src in profile.sources) or '-'}"
        ]
    return "\n".join(
        [
            f"extends: {profile.extends}; built-in rules: {len(builtin_rules())}; custom rules: {custom}"
            + (f"; plugins: {', '.join(profile.plugins)}" if profile.plugins else ""),
            f"layers: {layers or '-'}",
            f"disabled: {', '.join(disabled) or '-'}; severity overrides: {', '.join(overrides) or '-'}",
            f"exceptions: {len(profile.exceptions)}; ignored schemas: {', '.join(profile.ignore_schemas) or '-'}",
            "budgets: " + " ".join(f"{k}={v}" for k, v in profile.budgets.model_dump().items()),
            *conventions,
            *([f"plugins without active rules: {', '.join(idle)}"] if idle else []),
        ]
    )


def format_diff(diff: RunDiff, top_n: int = 10) -> str:
    lines = [
        f"runs {diff.run_a} -> {diff.run_b}: {len(diff.new)} new; {len(diff.resolved)} resolved; {diff.persistent} persistent"
    ]
    if diff.compared_categories is not None:
        lines.append(f"note: compared only categories {','.join(diff.compared_categories) or 'none'} (runs audited different categories)")
    if diff.new:
        shown = diff.new[:top_n]
        lines += [f"new (top {len(shown)} of {len(diff.new)}):", "|".join(FINDING_HEADER), *_row_lines(shown)]
    else:
        lines.append("new: none")
    if diff.resolved:
        shown = diff.resolved[:top_n]
        lines += [f"resolved (top {len(shown)} of {len(diff.resolved)}):", "sev|rule|object"]
        lines += ["|".join(cell(v) for v in (f.severity, f.rule_id, f.object_name)) for f in shown]
    else:
        lines.append("resolved: none")
    return "\n".join(lines)


def format_query_check(results: list[tuple[Severity, Issue]]) -> str:
    if not results:
        return "query: no issues"
    lines = [f"query: {len(results)} issue(s)", "rule|sev|message"]
    lines += ["|".join((cell(i.rule_id), cell(sev.value), cell(i.message))) for sev, i in results]
    return "\n".join(lines)
