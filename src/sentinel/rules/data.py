"""DAT_* rules: findings from opt-in sampled data checks. Counts only; no sampled value ever reaches a hit."""

from __future__ import annotations

from collections.abc import Iterator

from sentinel.models import Category, DataCheck, Severity, Snapshot
from sentinel.profile.schema import Profile
from sentinel.rules.base import Hit, qi, qn, rule


def _of(snap: Snapshot, kind: str) -> Iterator[DataCheck]:
    return (c for c in snap.data_checks if c.check == kind)


def _table_sql(fqn: str) -> tuple[str, str, str]:
    schema, name = fqn.split(".", 1)
    return schema, name, qn(schema, name)


def _plus(n: int) -> str:
    return f"{n}{'+' if n >= 1000 else ''}"


@rule(
    "DAT_NOT_NULL_CANDIDATE",
    Category.DAT,
    Severity.LOW,
    "A nullable column with no NULLs in a sample is a candidate for NOT NULL, which documents and enforces the invariant.",
)
def not_null_candidate(snap: Snapshot, profile: Profile) -> Iterator[Hit]:
    for c in _of(snap, "not_null_candidate"):
        if c.violations == 0:
            _, _, qname = _table_sql(c.table)
            yield Hit(
                "column",
                c.object_name,
                f"no NULLs in {c.sampled_rows} sampled rows; consider NOT NULL",
                f"ALTER TABLE {qname} ALTER COLUMN {qi(c.column)} SET NOT NULL;  -- verify on the full table first",
            )


@rule(
    "DAT_DUPLICATE_NATURAL_KEY",
    Category.DAT,
    Severity.HIGH,
    "Duplicates in a declared natural key mean the key is not enforced and joins will fan out.",
)
def duplicate_natural_key(snap: Snapshot, profile: Profile) -> Iterator[Hit]:
    for c in _of(snap, "duplicate_key"):
        if c.violations > 0:
            _, name, qname = _table_sql(c.table)
            cols = c.column.split(",")
            index = qi(f"{name}_{'_'.join(cols)}_key"[:63])
            parent = snap.table(c.table)
            partitioned = parent is not None and parent.is_partitioned
            note = (
                "-- partitioned table: CONCURRENTLY is not supported; this locks writes while building\n"
                if partitioned
                else ""
            )
            yield Hit(
                "natural_key",
                c.object_name,
                f"{_plus(c.violations)} duplicated key groups",
                f"-- deduplicate first\n{note}CREATE UNIQUE INDEX {'' if partitioned else 'CONCURRENTLY '}{index} "
                f"ON {qname} ({', '.join(qi(x) for x in cols)});",
            )


@rule(
    "DAT_ORPHAN_ROWS",
    Category.DAT,
    Severity.HIGH,
    "Rows pointing at missing parents break joins silently; a foreign key would have prevented them.",
)
def orphan_rows(snap: Snapshot, profile: Profile) -> Iterator[Hit]:
    for c in _of(snap, "orphan_rows"):
        if c.violations > 0:
            yield Hit("column", c.object_name, f"{_plus(c.violations)} rows reference missing {c.detail}", None)


@rule(
    "DAT_DOMAIN_VIOLATION",
    Category.DAT,
    Severity.MEDIUM,
    "Values outside the configured domain indicate dirty data or an unenforced enum.",
)
def domain_violation(snap: Snapshot, profile: Profile) -> Iterator[Hit]:
    for c in _of(snap, "domain"):
        if c.violations > 0:
            fix = None
            allowed = profile.data.domains.get(c.object_name)
            if allowed:
                _, name, qname = _table_sql(c.table)
                values = ", ".join("'" + v.replace("'", "''") + "'" for v in allowed)
                fix = (
                    f"ALTER TABLE {qname} ADD CONSTRAINT {qi(f'{name}_{c.column}_check'[:63])} "
                    f"CHECK ({qi(c.column)} IN ({values})) NOT VALID;"
                )
            yield Hit(
                "column",
                c.object_name,
                f"{c.violations} of {c.sampled_rows} sampled values outside the allowed domain",
                fix,
            )


@rule(
    "DAT_PII_DETECTED",
    Category.DAT,
    Severity.CRITICAL,
    "Personal data (email, CPF, card number) in an unmarked text column is a privacy and compliance risk.",
)
def pii_detected(snap: Snapshot, profile: Profile) -> Iterator[Hit]:
    for c in snap.data_checks:
        if c.check.startswith("pii:") and c.violations > 0:
            kind = c.check[4:]
            yield Hit(
                "column",
                c.object_name,
                f"{kind} found in {c.violations} of {c.sampled_rows} sampled values; protect or mark in data.sensitive_columns",
                None,
            )


@rule(
    "DAT_RELATIONSHIP_ORPHANS",
    Category.DAT,
    Severity.MEDIUM,
    "Rows whose documented relationship has no match in the parent table break joins silently.",
)
def relationship_orphans(snap: Snapshot, profile: Profile) -> Iterator[Hit]:
    for c in _of(snap, "rel_orphans"):
        if c.violations > 0:
            yield Hit("relationship", c.object_name, f"{c.violations} of {c.sampled_rows} rows in {c.table} have no match in {c.detail}", None)
