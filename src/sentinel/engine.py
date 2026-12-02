"""Pure rule evaluation over a snapshot, plus persisting the result as an audit run."""

from __future__ import annotations

import fnmatch
import logging
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from sentinel.errors import SentinelError
from sentinel.models import Category, Finding, Severity, Snapshot
from sentinel.profile.loader import profile_hash
from sentinel.profile.schema import ExceptionEntry, Profile
from sentinel.rules import REGISTRY
from sentinel.rules.base import active_rules
from sentinel.rules.custom import check_custom
from sentinel.sql.analysis import Issue, analyze
from sentinel.store import Store

log = logging.getLogger("sentinel.engine")


@dataclass
class Evaluation:
    findings: list[Finding] = field(default_factory=list)
    accepted: list[Finding] = field(default_factory=list)
    rule_errors: dict[str, str] = field(default_factory=dict)
    rules_run: int = 0


def parse_csv(raw: str | None) -> list[str] | None:
    items = [part.strip() for part in (raw or "").split(",") if part.strip()]
    return items or None


def parse_categories(raw: str | None) -> set[Category] | None:
    items = [i.upper() for i in parse_csv(raw) or []]
    if not items:
        return None
    bad = [i for i in items if i not in Category.__members__]
    if bad:
        raise SentinelError(f"Unknown category {', '.join(bad)}; valid: {', '.join(Category)}")
    return {Category(i) for i in items}


def parse_severity(raw: str | None) -> Severity | None:
    value = (raw or "").strip().upper()
    if not value:
        return None
    if value not in Severity.__members__:
        raise SentinelError(f"Unknown severity {value}; valid: {', '.join(Severity)}")
    return Severity(value)


def rule_rationale(rule_id: str, profile: Profile) -> str:
    spec = REGISTRY.get(rule_id)
    if spec is not None:
        return spec.rationale
    custom = next((r for r in profile.custom_rules if r.id == rule_id), None)
    return custom.description if custom else ""


def _is_accepted(finding: Finding, exceptions: list[ExceptionEntry], today: date) -> bool:
    for entry in exceptions:
        if entry.rule not in ("*", finding.rule_id):
            continue
        if entry.expires is not None and entry.expires < today:
            continue
        name = finding.object_name
        if fnmatch.fnmatchcase(name, entry.object) or name.startswith((entry.object + ".", entry.object + "->")):
            return True
    return False


def severity_for(rule_id: str, default: Severity, profile: Profile) -> Severity | None:
    """None means the rule is disabled."""
    cfg = profile.rules.get(rule_id)
    if cfg is None:
        return default
    if not cfg.enabled:
        return None
    return cfg.severity or default


MAX_SQL_CHARS = 100_000


def check_sql(
    sql: str,
    profile: Profile,
    indexed: Mapping[str, frozenset[str]] | None = None,
) -> list[tuple[Severity, Issue]]:
    """Lint a SQL string with the QRY analysis, honouring the profile's rule switches and severities."""
    if not sql.strip():
        raise SentinelError("sql is empty; pass the statement to check")
    if len(sql) > MAX_SQL_CHARS:
        raise SentinelError(f"sql too large (max {MAX_SQL_CHARS} chars); check one statement at a time")
    results: list[tuple[Severity, Issue]] = []
    for issue in analyze(sql, indexed=indexed, large_offset=profile.queries.large_offset):
        spec = REGISTRY.get(issue.rule_id)
        severity = severity_for(issue.rule_id, spec.severity if spec else Severity.MEDIUM, profile)
        if severity is not None:
            results.append((severity, issue))
    return sorted(results, key=lambda r: r[0].rank)


def _run_check(ev: Evaluation, rule_id: str, fn: Any) -> list[Any] | None:
    """Run a check function, isolating exceptions. Returns list of hits or None if exception."""
    try:
        return list(fn())
    except Exception as exc:  # one broken rule must never kill the audit
        ev.rule_errors[rule_id] = f"{type(exc).__name__}: {exc}"
        log.exception("rule_failed", extra={"ctx": {"rule_id": rule_id}})
        return None


def evaluate(
    snap: Snapshot,
    profile: Profile,
    categories: set[Category] | None = None,
    today: date | None = None,
) -> Evaluation:
    today = today or date.today()
    ev = Evaluation()
    raw: list[Finding] = []

    for spec in active_rules(profile):
        if categories is not None and spec.category not in categories:
            continue
        severity = severity_for(spec.id, spec.severity, profile)
        if severity is None:
            continue
        ev.rules_run += 1
        hits = _run_check(ev, spec.id, lambda: spec.check(snap, profile))
        if hits is not None:
            raw.extend(Finding(spec.id, spec.category, severity, *hit) for hit in hits)

    if categories is None or Category.CUSTOM in categories:
        for custom in profile.custom_rules:
            severity = severity_for(custom.id, custom.severity, profile)
            if severity is None:
                continue
            ev.rules_run += 1
            hits = _run_check(ev, custom.id, lambda: check_custom(custom, snap, profile))
            if hits is not None:
                raw.extend(Finding(custom.id, Category.CUSTOM, severity, *hit) for hit in hits)

    seen: set[str] = set()
    for finding in sorted(raw, key=lambda f: (f.severity.rank, f.rule_id, f.object_name)):
        if finding.fingerprint in seen:
            continue
        seen.add(finding.fingerprint)
        (ev.accepted if _is_accepted(finding, profile.exceptions, today) else ev.findings).append(finding)
    return ev


def summarize(ev: Evaluation, notes: Sequence[str] = ()) -> dict[str, Any]:
    by_severity = Counter(f.severity.value for f in ev.findings)
    by_category = Counter(f.category.value for f in ev.findings)
    return {
        "open": len(ev.findings),
        "accepted": len(ev.accepted),
        "by_severity": {s.value: by_severity.get(s.value, 0) for s in Severity},
        "by_category": {c.value: by_category[c.value] for c in Category if by_category.get(c.value)},
        "rules_run": ev.rules_run,
        "rule_errors": ev.rule_errors,
        "notes": list(notes),
    }


def record_audit(
    store: Store,
    profile: Profile,
    snap: Snapshot,
    categories: set[Category] | None = None,
    today: date | None = None,
    target: str | None = None,
) -> int:
    run_id = store.create_run(profile_hash(profile), target)
    try:
        ev = evaluate(snap, profile, categories, today)
        summary = summarize(ev, snap.notes)
        summary["categories"] = sorted(c.value for c in categories) if categories else None
        store.complete_run(run_id, snap, summary, ev.findings, ev.accepted)
    except Exception as exc:
        store.fail_run(run_id, f"{type(exc).__name__}: {exc}")
        raise
    log.info("audit_completed", extra={"ctx": {"run_id": run_id, "open": len(ev.findings)}})
    return run_id
