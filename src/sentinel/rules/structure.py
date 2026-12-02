"""STR_* rules: keys, indexes, types and documentation."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterator

from sentinel.models import Category, Index, Severity, Snapshot, Table
from sentinel.profile.schema import Profile
from sentinel.rules.base import Hit, alter_kw, col_fqn, qi, qn, rule
from sentinel.relationships import relationship_problems

_KEY_TYPES = ("int2", "int4", "int8", "uuid")
_NEXTVAL = re.compile(r"nextval\('([^']+)'")
_USING = re.compile(r" USING (.+)$")


def _index_name(table: str, columns: tuple[str, ...]) -> str:
    return f"{table}_{'_'.join(columns)}_idx"[:63]


def _alter_column(t: Table, column: str, clause: str) -> str:
    return f"ALTER TABLE {qn(t.schema, t.name)} ALTER COLUMN {qi(column)} {clause};"


@rule(
    "STR_NO_PK",
    Category.STR,
    Severity.HIGH,
    "Tables without a primary key allow duplicate rows and break logical replication and many ORMs/tools.",
)
def no_pk(snap: Snapshot, profile: Profile) -> Iterator[Hit]:
    for t in snap.tables:
        if t.kind == "table" and not t.primary_key:
            yield Hit(
                t.kind,
                t.fqn,
                "table has no primary key",
                f"ALTER TABLE {qn(t.schema, t.name)} ADD COLUMN id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY;",
            )


@rule(
    "STR_FK_NOT_INDEXED",
    Category.STR,
    Severity.MEDIUM,
    "Unindexed foreign keys make joins and ON DELETE checks on the parent scan the whole child table.",
)
def fk_not_indexed(snap: Snapshot, profile: Profile) -> Iterator[Hit]:
    partitioned = {t.fqn for t in snap.tables if t.is_partitioned}
    by_table: dict[str, list[Index]] = defaultdict(list)
    for i in snap.indexes:
        by_table[i.table_fqn].append(i)
    for f in snap.foreign_keys:
        n = len(f.columns)
        covered = any(
            not i.is_partial and i.columns and len(i.columns) >= n and set(i.columns[:n]) == set(f.columns)
            for i in by_table[f.table_fqn]
        )
        if not covered:
            cols = ", ".join(qi(c) for c in f.columns)
            is_part = f.table_fqn in partitioned
            fix = (
                f"CREATE INDEX {'' if is_part else 'CONCURRENTLY '}IF NOT EXISTS {qi(_index_name(f.table, f.columns))} "
                f"ON {qn(f.schema, f.table)} ({cols});"
            )
            if is_part:
                fix = "-- partitioned table: CONCURRENTLY is not supported; this locks writes while building\n" + fix
            yield Hit("foreign_key", f"{f.table_fqn}.{','.join(f.columns)}", f"FK to {f.ref_fqn} has no index", fix)


@rule(
    "STR_DUPLICATE_INDEX",
    Category.STR,
    Severity.MEDIUM,
    "Duplicate indexes double write cost and storage without speeding up reads.",
)
def duplicate_index(snap: Snapshot, profile: Profile) -> Iterator[Hit]:
    partitioned = {t.fqn for t in snap.tables if t.is_partitioned}
    groups: dict[tuple[str, str], list[Index]] = defaultdict(list)
    for i in snap.indexes:
        if not i.columns or i.is_partial:
            continue  # expression and partial indexes are not comparable by columns
        match = _USING.search(i.definition)
        spec = match.group(1).strip() if match else f"btree ({', '.join(i.columns)})"
        groups[(i.table_fqn, spec)].append(i)
    for group in groups.values():
        if len(group) < 2:
            continue
        keep, *dupes = sorted(group, key=lambda i: (not i.is_primary, not i.is_unique, i.name))
        for d in dupes:
            concurrently = "" if d.table_fqn in partitioned else "CONCURRENTLY "
            drop_sql = f"DROP INDEX {concurrently}{qn(d.schema, d.name)};"
            if d.is_unique:
                drop_sql = f"-- if this index backs a constraint, use ALTER TABLE ... DROP CONSTRAINT instead\n{drop_sql}"
            yield Hit(
                "index",
                f"{d.schema}.{d.name}",
                f"duplicates {keep.name} on ({', '.join(d.columns)})",
                drop_sql,
            )


@rule(
    "STR_UNUSED_INDEX",
    Category.STR,
    Severity.LOW,
    "Indexes never scanned since the last stats reset cost writes and storage; confirm on replicas before dropping.",
)
def unused_index(snap: Snapshot, profile: Profile) -> Iterator[Hit]:
    partitioned = {t.fqn for t in snap.tables if t.is_partitioned}
    for i in snap.indexes:
        if i.table_fqn in partitioned:
            continue  # parent indexes of partitioned tables have no scan stats
        if i.scans == 0 and not i.is_primary and not i.is_unique:
            yield Hit("index", f"{i.schema}.{i.name}", "0 scans since stats reset", f"DROP INDEX CONCURRENTLY {qn(i.schema, i.name)};")


@rule(
    "STR_TIMESTAMPTZ",
    Category.STR,
    Severity.MEDIUM,
    "timestamp without time zone loses the offset; timestamptz stores an absolute instant (PostgreSQL wiki: Don't Do This).",
)
def timestamptz(snap: Snapshot, profile: Profile) -> Iterator[Hit]:
    for t in snap.tables:
        if t.kind != "table":
            continue
        for c in t.columns:
            if c.udt_name == "timestamp":
                yield Hit(
                    "column",
                    col_fqn(t, c.name),
                    "timestamp without time zone",
                    "-- assumes stored values are UTC; rewrites the table (takes a lock)\n"
                    + _alter_column(t, c.name, f"TYPE timestamptz USING {qi(c.name)} AT TIME ZONE 'UTC'"),
                )


@rule(
    "STR_IDENTITY",
    Category.STR,
    Severity.LOW,
    "serial has permission and ownership quirks; identity columns are the SQL-standard replacement (PostgreSQL wiki).",
)
def identity(snap: Snapshot, profile: Profile) -> Iterator[Hit]:
    for t in snap.tables:
        if t.kind != "table":
            continue
        for c in t.columns:
            match = _NEXTVAL.search(c.default or "")
            if match and not c.is_identity:
                table_sql = qn(t.schema, t.name)
                column_sql = qi(c.name)
                table_sql_escaped = table_sql.replace("'", "''")
                column_name_escaped = c.name.replace("'", "''")

                steps = [
                    "-- run in one transaction",
                    _alter_column(t, c.name, "DROP DEFAULT"),
                    f"DROP SEQUENCE {match.group(1)};",
                ]

                if c.nullable:
                    steps.append(_alter_column(t, c.name, "SET NOT NULL"))

                steps.extend([
                    _alter_column(t, c.name, "ADD GENERATED BY DEFAULT AS IDENTITY"),
                    f"SELECT setval(pg_get_serial_sequence('{table_sql_escaped}', '{column_name_escaped}'), "
                    f"COALESCE(max({column_sql}), 0) + 1, false) FROM {table_sql};",
                ])

                fix = "\n".join(steps)
                yield Hit("column", col_fqn(t, c.name), "serial/sequence default instead of identity", fix)


@rule(
    "STR_JSONB",
    Category.STR,
    Severity.LOW,
    "jsonb is indexable and faster to query; json only keeps the raw text.",
)
def jsonb(snap: Snapshot, profile: Profile) -> Iterator[Hit]:
    for t in snap.tables:
        if t.kind != "table":
            continue
        for c in t.columns:
            if c.udt_name == "json":
                yield Hit("column", col_fqn(t, c.name), "json instead of jsonb", _alter_column(t, c.name, f"TYPE jsonb USING {qi(c.name)}::jsonb"))


@rule(
    "STR_MONEY_TYPE",
    Category.STR,
    Severity.HIGH,
    "Floating point cannot represent money exactly and the money type depends on lc_monetary; use numeric.",
)
def money_type(snap: Snapshot, profile: Profile) -> Iterator[Hit]:
    patterns = [p.lower() for p in profile.naming.money_column_patterns]
    for t in snap.tables:
        if t.kind != "table":
            continue
        for c in t.columns:
            is_float_money = c.udt_name in ("float4", "float8") and any(p in c.name.lower() for p in patterns)
            if c.udt_name == "money" or is_float_money:
                yield Hit(
                    "column",
                    col_fqn(t, c.name),
                    f"monetary value stored as {c.data_type}",
                    _alter_column(t, c.name, f"TYPE numeric(18,2) USING {qi(c.name)}::numeric(18,2)"),
                )


@rule(
    "STR_NO_CHAR_N",
    Category.STR,
    Severity.LOW,
    "char(n) pads with spaces and is never faster than text/varchar in PostgreSQL (wiki: Don't Do This).",
)
def no_char_n(snap: Snapshot, profile: Profile) -> Iterator[Hit]:
    for t in snap.tables:
        if t.kind != "table":
            continue
        for c in t.columns:
            if c.udt_name == "bpchar":
                yield Hit("column", col_fqn(t, c.name), f"{c.data_type} pads with spaces", _alter_column(t, c.name, "TYPE text"))


@rule(
    "STR_PUBLIC_SCHEMA",
    Category.STR,
    Severity.LOW,
    "Business tables in public mix with extensions and defaults; dedicated schemas give ownership and permission boundaries.",
)
def public_schema(snap: Snapshot, profile: Profile) -> Iterator[Hit]:
    for t in snap.tables:
        if t.kind == "table" and t.schema == "public":
            yield Hit(t.kind, t.fqn, "table lives in schema public", f"-- pick the right schema\nALTER TABLE {qn(t.schema, t.name)} SET SCHEMA app;")


@rule(
    "STR_MISSING_COMMENT",
    Category.STR,
    Severity.INFO,
    "COMMENT ON documents meaning inside the database, where agents and catalog tools can read it.",
)
def missing_comment(snap: Snapshot, profile: Profile) -> Iterator[Hit]:
    for t in snap.tables:
        if not (t.comment or "").strip():
            yield Hit(t.kind, t.fqn, f"{t.kind} has no comment", f"COMMENT ON {alter_kw(t)} {qn(t.schema, t.name)} IS '<describe the purpose>';")


def guess_reference(snap: Snapshot, schema: str, base: str) -> Table | None:
    candidates = [base, f"{base}s", f"{base}es"] + ([f"{base[:-1]}ies"] if base.endswith("y") else [])
    for name in candidates:
        found = snap.table(f"{schema}.{name}")
        if found is not None and found.kind == "table":
            return found
    for name in candidates:
        for t in snap.tables:
            if t.name == name and t.kind == "table":
                return t
    return None


_guess_reference = guess_reference  # backwards-compatible alias


@rule(
    "STR_IMPLICIT_FK",
    Category.STR,
    Severity.MEDIUM,
    "A *_id column without a foreign key lets orphan rows in and hides the relationship from tools.",
)
def implicit_fk(snap: Snapshot, profile: Profile) -> Iterator[Hit]:
    fk_columns: dict[str, set[str]] = defaultdict(set)
    for f in snap.foreign_keys:
        fk_columns[f.table_fqn].update(f.columns)
    for t in snap.tables:
        if t.kind != "table":
            continue
        for c in t.columns:
            if (
                not c.name.endswith("_id")
                or c.udt_name not in _KEY_TYPES
                or c.name in t.primary_key
                or c.name in fk_columns[t.fqn]
            ):
                continue
            ref = guess_reference(snap, t.schema, c.name[:-3])
            fix = None
            if ref is not None and len(ref.primary_key) == 1:
                constraint = qi(f"{t.name}_{c.name}_fkey"[:63])
                table_sql = qn(t.schema, t.name)
                fix = (
                    f"ALTER TABLE {table_sql} ADD CONSTRAINT {constraint} FOREIGN KEY ({qi(c.name)}) "
                    f"REFERENCES {qn(ref.schema, ref.name)} ({qi(ref.primary_key[0])}) NOT VALID;\n"
                    f"ALTER TABLE {table_sql} VALIDATE CONSTRAINT {constraint};"
                )
            target = f" (likely {ref.fqn})" if ref else ""
            yield Hit("column", col_fqn(t, c.name), f"looks like a foreign key but has no constraint{target}", fix)


@rule(
    "STR_RELATIONSHIP_INVALID",
    Category.STR,
    Severity.MEDIUM,
    "A documented relationship that points at missing tables/columns, mismatched types or a non-unique parent key cannot be trusted.",
)
def relationship_invalid(snap: Snapshot, profile: Profile) -> Iterator[Hit]:
    for rel in profile.relationships:
        for _, key, message in relationship_problems(snap, rel):
            yield Hit("relationship", rel.label + key, message, None)
