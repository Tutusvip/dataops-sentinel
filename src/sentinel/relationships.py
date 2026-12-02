"""Documented relationships: pure structural validation shared by the STR rule and the data collector."""

from __future__ import annotations

from sentinel.models import Snapshot
from sentinel.profile.schema import Relationship

FATAL = "fatal"  # the relationship cannot be probed
WARN = "warn"


def relationship_problems(snap: Snapshot, rel: Relationship) -> list[tuple[str, str, str]]:
    """One (severity, key suffix, message) per structural problem of a configured relationship."""
    child, parent = snap.table(rel.child), snap.table(rel.parent)
    problems: list[tuple[str, str, str]] = []
    if child is None:
        problems.append((FATAL, f"#missing:{rel.child}", f"child table {rel.child} does not exist"))
    if parent is None:
        problems.append((FATAL, f"#missing:{rel.parent}", f"parent table {rel.parent} does not exist"))
    if child is None or parent is None:
        return problems
    missing = False
    for table, cols in ((child, rel.columns), (parent, rel.parent_columns)):
        for name in cols:
            if table.column(name) is None:
                missing = True
                problems.append((FATAL, f"#missing:{table.fqn}.{name}", f"column {table.fqn}.{name} does not exist"))
    if missing:
        return problems
    for c_name, p_name in zip(rel.columns, rel.parent_columns, strict=True):
        c_type, p_type = child.column(c_name).data_type, parent.column(p_name).data_type
        if c_type != p_type:
            problems.append((FATAL, f"#type:{c_name}", f"type mismatch: {child.fqn}.{c_name} is {c_type} but {parent.fqn}.{p_name} is {p_type}"))
    if not _is_unique(snap, parent.fqn, parent.primary_key, set(rel.parent_columns)):
        problems.append((WARN, "#not_unique", f"parent key is not unique: {parent.fqn}({','.join(rel.parent_columns)}) has no PK/UNIQUE"))
    return problems


def _is_unique(snap: Snapshot, fqn: str, primary_key: tuple[str, ...], cols: set[str]) -> bool:
    if primary_key and set(primary_key) <= cols:
        return True
    return any(
        i.table_fqn == fqn and i.is_unique and not i.is_partial and i.columns and set(i.columns) <= cols
        for i in snap.indexes
    )


def probeable(snap: Snapshot, rel: Relationship) -> bool:
    return not any(sev == FATAL for sev, _, _ in relationship_problems(snap, rel))
