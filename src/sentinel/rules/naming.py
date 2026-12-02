"""NAM_* rules: identifier naming conventions."""

from __future__ import annotations

import re
from collections.abc import Iterator

from sentinel.models import Category, Severity, Snapshot
from sentinel.profile.schema import Profile
from sentinel.rules.base import (
    Hit,
    col_fqn,
    is_plural,
    qi,
    qn,
    rename_column_sql,
    rename_table_sql,
    rule,
    singular,
    to_snake,
)
from sentinel.rules.reserved import RESERVED_WORDS

SNAKE = re.compile(r"^[a-z][a-z0-9]*(_[a-z0-9]+)*$")
PG_MAX_IDENTIFIER_BYTES = 63


def _slug(name: str) -> str:
    """Lowercase, runs of non [a-z0-9] become '_', trimmed (e.g. '@MINHATABELA' -> 'minhatabela')."""
    return re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")


@rule(
    "NAM_SNAKE_CASE",
    Category.NAM,
    Severity.MEDIUM,
    "PostgreSQL folds unquoted names to lower case; mixed case forces double quotes everywhere and causes "
    "'relation does not exist' bugs. Use lower snake_case.",
)
def snake_case(snap: Snapshot, profile: Profile) -> Iterator[Hit]:
    for t in snap.tables:
        if not SNAKE.match(t.name):
            yield Hit(t.kind, t.fqn, f"'{t.name}' is not snake_case", rename_table_sql(t, to_snake(t.name)))
        for c in t.columns:
            if not SNAKE.match(c.name):
                yield Hit(
                    "column",
                    col_fqn(t, c.name),
                    f"'{c.name}' is not snake_case",
                    rename_column_sql(t, c.name, to_snake(c.name)),
                )


@rule(
    "NAM_MAX_LENGTH",
    Category.NAM,
    Severity.LOW,
    "PostgreSQL silently truncates identifiers to 63 bytes, so names at the limit were probably cut and can collide.",
)
def max_length(snap: Snapshot, profile: Profile) -> Iterator[Hit]:
    for t in snap.tables:
        if len(t.name.encode()) >= PG_MAX_IDENTIFIER_BYTES:
            yield Hit(t.kind, t.fqn, "name reached the 63-byte limit (likely truncated)")
        for c in t.columns:
            if len(c.name.encode()) >= PG_MAX_IDENTIFIER_BYTES:
                yield Hit("column", col_fqn(t, c.name), "name reached the 63-byte limit (likely truncated)")


@rule(
    "NAM_RESERVED_WORD",
    Category.NAM,
    Severity.MEDIUM,
    "SQL reserved or ambiguous words (user, order, date...) need quoting and confuse readers and tools.",
)
def reserved_word(snap: Snapshot, profile: Profile) -> Iterator[Hit]:
    for t in snap.tables:
        if t.name.lower() in RESERVED_WORDS:
            new = f"{to_snake(t.schema)}_{t.name.lower()}"
            yield Hit(t.kind, t.fqn, f"'{t.name}' is a reserved/ambiguous word; e.g. '{new}'", rename_table_sql(t, new))
        for c in t.columns:
            if c.name.lower() in RESERVED_WORDS:
                new = f"{singular(to_snake(t.name))}_{c.name.lower()}"
                yield Hit(
                    "column",
                    col_fqn(t, c.name),
                    f"'{c.name}' is a reserved/ambiguous word; e.g. '{new}'",
                    rename_column_sql(t, c.name, new),
                )


@rule(
    "NAM_PK_NAME",
    Category.NAM,
    Severity.LOW,
    "A single-column primary key named id makes joins predictable (foreign key column = <table>_id).",
)
def pk_name(snap: Snapshot, profile: Profile) -> Iterator[Hit]:
    template = profile.naming.pk_column
    for t in snap.tables:
        if t.kind != "table" or len(t.primary_key) != 1:
            continue
        expected = template.replace("{table}", _slug(t.name))
        pk = t.primary_key[0]
        if pk == expected:
            continue
        if expected in {c.name for c in t.columns}:
            yield Hit(t.kind, t.fqn, f"primary key column is '{pk}', expected '{expected}' (a '{expected}' column already exists)", None)
        else:
            yield Hit(t.kind, t.fqn, f"primary key column is '{pk}', expected '{expected}'", rename_column_sql(t, pk, expected))


@rule(
    "NAM_FK_NAME",
    Category.NAM,
    Severity.LOW,
    "Foreign key columns ending in _id make relationships obvious and joins predictable.",
)
def fk_name(snap: Snapshot, profile: Profile) -> Iterator[Hit]:
    for f in snap.foreign_keys:
        if len(f.columns) == 1 and not f.columns[0].endswith("_id"):
            expected = f"{singular(to_snake(f.ref_table))}_id"
            t = snap.table(f.table_fqn)
            fix = rename_column_sql(t, f.columns[0], expected) if t else None
            yield Hit("column", f"{f.table_fqn}.{f.columns[0]}", f"FK column should end in _id (e.g. '{expected}')", fix)


@rule(
    "NAM_BOOLEAN_PREFIX",
    Category.NAM,
    Severity.LOW,
    "Boolean columns read as questions (is_active, has_children), which removes ambiguity.",
)
def boolean_prefix(snap: Snapshot, profile: Profile) -> Iterator[Hit]:
    prefixes = tuple(profile.naming.boolean_prefixes)
    if not prefixes:
        return
    for t in snap.tables:
        for c in t.columns:
            if c.udt_name == "bool" and not c.name.startswith(prefixes):
                yield Hit(
                    "column",
                    col_fqn(t, c.name),
                    f"boolean should start with {'/'.join(prefixes)}",
                    rename_column_sql(t, c.name, f"is_{c.name}"),
                )


@rule(
    "NAM_TEMPORAL_SUFFIX",
    Category.NAM,
    Severity.LOW,
    "Timestamps end in _at and dates in _date so type and meaning are clear from the name.",
)
def temporal_suffix(snap: Snapshot, profile: Profile) -> Iterator[Hit]:
    n = profile.naming
    for t in snap.tables:
        for c in t.columns:
            if c.udt_name in ("timestamptz", "timestamp"):
                kind, suffixes, prefixes = "timestamp", tuple(n.timestamp_suffixes), tuple(n.timestamp_prefixes)
            elif c.udt_name == "date":
                kind, suffixes, prefixes = "date", tuple(n.date_suffixes), tuple(n.date_prefixes)
            else:
                continue
            if not suffixes:
                continue
            low = c.name.lower()
            if low.endswith(tuple(x.lower() for x in suffixes)) or (
                prefixes and low.startswith(tuple(x.lower() for x in prefixes))
            ):
                continue
            expected = f"{kind} should end with {'/'.join(suffixes)}"
            if prefixes:
                expected += f" or start with {'/'.join(prefixes)}"
            yield Hit("column", col_fqn(t, c.name), expected, rename_column_sql(t, c.name, f"{c.name}{suffixes[0]}"))


@rule(
    "NAM_NO_HUNGARIAN",
    Category.NAM,
    Severity.LOW,
    "Type prefixes like tb_/tbl_/col_ add noise; the catalog already knows the object type.",
)
def no_hungarian(snap: Snapshot, profile: Profile) -> Iterator[Hit]:
    prefixes = tuple(profile.naming.forbidden_prefixes)
    if not prefixes:
        return
    for t in snap.tables:
        snake = to_snake(t.name)
        prefix = next((p for p in prefixes if snake.startswith(p)), None)
        if prefix:
            yield Hit(t.kind, t.fqn, f"type prefix '{prefix}' in name", rename_table_sql(t, snake[len(prefix):] or snake))
        for c in t.columns:
            snake_c = to_snake(c.name)
            prefix_c = next((p for p in prefixes if snake_c.startswith(p)), None)
            if prefix_c:
                yield Hit(
                    "column",
                    col_fqn(t, c.name),
                    f"type prefix '{prefix_c}' in name",
                    rename_column_sql(t, c.name, snake_c[len(prefix_c):] or snake_c),
                )


@rule(
    "NAM_PLURALITY_CONSISTENT",
    Category.NAM,
    Severity.LOW,
    "Mixing singular and plural table names makes names unguessable; pick one convention.",
)
def plurality_consistent(snap: Snapshot, profile: Profile) -> Iterator[Hit]:
    tables = [t for t in snap.tables if t.kind == "table"]
    plural = {t.fqn: is_plural(to_snake(t.name).split("_")[-1]) for t in tables}
    mode = profile.naming.table_plurality
    if mode == "consistent":
        n_plural = sum(plural.values())
        n_singular = len(plural) - n_plural
        if n_plural == n_singular:
            return
        target, why = ("plural" if n_plural > n_singular else "singular"), "most"
    else:
        target, why = mode, "the profile requires"
    for t in tables:
        actual = "plural" if plural[t.fqn] else "singular"
        if actual != target:
            yield Hit(t.kind, t.fqn, f"'{t.name}' is {actual} but {why} tables are {target}")


@rule(
    "NAM_INDEX_NAME",
    Category.NAM,
    Severity.INFO,
    "Index suffixes (_pkey, _key, _idx) follow PostgreSQL defaults and reveal the index purpose.",
)
def index_name(snap: Snapshot, profile: Profile) -> Iterator[Hit]:
    for i in snap.indexes:
        if i.is_constraint:
            continue  # named after its PRIMARY KEY / UNIQUE constraint
        if i.is_primary:
            ok, suffix = i.name.endswith("_pkey"), "_pkey"
        elif i.is_unique:
            ok, suffix = i.name.endswith(("_key", "_idx", "_uniq")), "_key"
        else:
            ok, suffix = i.name.endswith("_idx"), "_idx"
        if not ok:
            new = f"{i.table}_{'_'.join(i.columns) or 'expr'}{suffix}"[:63]
            yield Hit(
                "index",
                f"{i.schema}.{i.name}",
                f"index name should end with {suffix}",
                f"ALTER INDEX {qn(i.schema, i.name)} RENAME TO {qi(new)};",
            )
