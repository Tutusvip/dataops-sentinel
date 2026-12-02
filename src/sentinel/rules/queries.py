"""QRY_* rules: static analysis of view/function/workload SQL (pure; sqlglot parsing is cached)."""

from __future__ import annotations

from collections.abc import Iterator

from sentinel.models import SENTINEL_MARKER, Category, QuerySource, Severity, Snapshot
from sentinel.profile.schema import Profile
from sentinel.rules.base import CheckFn, Hit, rule
from sentinel.sql.analysis import analyze, is_system_only, one_line


# ETL full reloads and migrations legitimately run these in production; flag them in code, not in the workload.
_NOT_FOR_WORKLOAD = frozenset({"QRY_DESTRUCTIVE_DDL", "QRY_UPDATE_DELETE_NO_WHERE"})


_EXTERNAL = frozenset({"workload", "etl"})


def _skip(source: QuerySource) -> bool:
    return source.kind in _EXTERNAL and is_system_only(source.sql)


def _message(source: QuerySource, text: str) -> str:
    msg = f"{text} [{source.kind}]"
    return f"{msg}: {one_line(source.sql)}" if source.kind == "workload" else msg


def _make_check(rule_id: str) -> CheckFn:
    def check(snap: Snapshot, profile: Profile) -> Iterator[Hit]:
        indexed = snap.indexed_leading_columns
        for source in snap.queries:
            if _skip(source) or (source.kind in _EXTERNAL and rule_id in _NOT_FOR_WORKLOAD):
                continue
            reload_ok = profile.queries.allow_truncate_reload and source.kind == "function"
            for issue in analyze(
                source.sql, indexed=indexed, large_offset=profile.queries.large_offset, allow_truncate_reload=reload_ok
            ):
                if issue.rule_id == rule_id:
                    yield Hit("query", source.name, _message(source, issue.message), None)

    return check


_ANALYSIS_RULES = (
    ("QRY_SELECT_STAR", Severity.MEDIUM, "SELECT * couples code to column order and breaks on schema change; list the columns you need."),
    ("QRY_UPDATE_DELETE_NO_WHERE", Severity.CRITICAL, "UPDATE or DELETE without WHERE rewrites or removes every row; confirm it is intentional."),
    ("QRY_DESTRUCTIVE_DDL", Severity.CRITICAL, "DROP, TRUNCATE and ALTER inside application code or functions can destroy data; use migrations."),
    ("QRY_IMPLICIT_JOIN", Severity.LOW, "Comma-separated FROM lists hide join conditions in WHERE and risk accidental cross joins; use JOIN ... ON."),
    ("QRY_NOT_IN_SUBQUERY", Severity.MEDIUM, "NOT IN (subquery) returns no rows if the subquery yields a NULL; use NOT EXISTS (wiki: Don't Do This)."),
    ("QRY_FUNCTION_ON_INDEXED_COLUMN", Severity.MEDIUM, "Wrapping an indexed column in a function in WHERE prevents index use; compare the bare column or add an expression index."),
    ("QRY_LARGE_OFFSET", Severity.LOW, "Large OFFSET scans and discards rows, slowing down with depth; use keyset pagination (wiki: Don't Do This)."),
)

for _id, _sev, _why in _ANALYSIS_RULES:
    rule(_id, Category.QRY, _sev, _why)(_make_check(_id))


@rule(
    "QRY_UNPARSEABLE",
    Category.QRY,
    Severity.INFO,
    "SQL that sqlglot cannot parse (e.g. PL/pgSQL bodies) is not statically analysed; review it manually.",
)
def unparseable(snap: Snapshot, profile: Profile) -> Iterator[Hit]:
    for source in snap.queries:
        if _skip(source):
            continue
        for issue in analyze(source.sql):
            if issue.rule_id == "QRY_UNPARSEABLE":
                yield Hit("query", source.name, _message(source, issue.message), None)


@rule(
    "QRY_TOP_COST",
    Category.QRY,
    Severity.INFO,
    "The workload statements with the highest total execution time are the best optimisation candidates.",
)
def top_cost(snap: Snapshot, profile: Profile) -> Iterator[Hit]:
    workload = [q for q in snap.queries if q.kind == "workload" and not _skip(q) and SENTINEL_MARKER not in q.sql]
    workload.sort(key=lambda q: q.total_ms or 0.0, reverse=True)
    for q in workload[: profile.queries.top_cost_report]:
        yield Hit(
            "query",
            q.name,
            f"top cost: {q.calls} calls, total {(q.total_ms or 0.0):.0f} ms, mean {(q.mean_ms or 0.0):.1f} ms: {one_line(q.sql)}",
            None,
        )
