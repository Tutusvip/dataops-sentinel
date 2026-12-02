"""Opt-in sampled data checks. Sampled rows live only in local variables; only counts leave this module."""

from __future__ import annotations

import fnmatch
from collections import defaultdict

import asyncpg

from sentinel.collectors.pii import classify_strength
from sentinel.models import DataCheck, Snapshot, Table
from sentinel.profile.schema import DataConfig, Relationship
from sentinel.relationships import probeable
from sentinel.rules.base import qi, qn
from sentinel.rules.structure import guess_reference

TEXT_TYPES = ("text", "varchar", "bpchar", "citext")
KEY_TYPES = ("int2", "int4", "int8", "uuid")
GROUP_LIMIT = 1000
WEAK_RATIO = 0.5  # bare digit runs only count as PII when at least this share of non-null values match


def _error_name(exc: Exception) -> str:
    # Class name only: server messages can quote row values, so they are never copied into notes.
    return type(exc).__name__


def _candidates(snap: Snapshot, cfg: DataConfig) -> list[Table]:
    return [
        t
        for t in snap.tables
        if t.kind == "table" and (not cfg.tables or any(fnmatch.fnmatchcase(t.fqn, g) for g in cfg.tables))
    ]


async def _relationship_checks(
    conn: asyncpg.Connection, snap: Snapshot, relationships: list[Relationship]
) -> tuple[list[DataCheck], list[str]]:
    """Orphan counts for documented relationships; only counts are kept."""
    checks: list[DataCheck] = []
    notes: list[str] = []
    for rel in relationships:
        if not probeable(snap, rel):
            notes.append(f"{rel.label} skipped: structure is invalid (see STR_RELATIONSHIP_INVALID)")
            continue
        child, parent = snap.table(rel.child), snap.table(rel.parent)
        not_null = " AND ".join(f"c.{qi(c)} IS NOT NULL" for c in rel.columns)
        match = " AND ".join(f"p.{qi(pc)} = c.{qi(c)}" for c, pc in zip(rel.columns, rel.parent_columns, strict=True))
        base = f"FROM {qn(child.schema, child.name)} c WHERE {not_null}"
        try:
            total = await conn.fetchval(f"SELECT count(*) {base}")
            orphans = await conn.fetchval(
                f"SELECT count(*) {base} AND NOT EXISTS (SELECT 1 FROM {qn(parent.schema, parent.name)} p WHERE {match})"
            )
        except Exception as exc:  # noqa: BLE001 - class name only, never the message
            notes.append(f"{rel.label} skipped ({_error_name(exc)})")
            continue
        checks.append(DataCheck("rel_orphans", rel.label, child.fqn, ",".join(rel.columns), int(total), int(orphans), parent.fqn))
    return checks, notes


async def collect_data_checks(
    conn: asyncpg.Connection, snap: Snapshot, cfg: DataConfig, relationships: list[Relationship] | None = None
) -> tuple[list[DataCheck], list[str]]:
    checks: list[DataCheck] = []
    notes: list[str] = []
    if relationships:
        checks, notes = await _relationship_checks(conn, snap, relationships)
    for table in _candidates(snap, cfg) if cfg.enabled else []:
        try:
            table_checks, table_notes = await _check_table(conn, snap, cfg, table)
        except asyncpg.PostgresError as exc:
            notes.append(f"data checks skipped for {table.fqn} ({_error_name(exc)})")
            continue
        checks.extend(table_checks)
        notes.extend(table_notes)
    return checks, notes


def _pii_checks(table: Table, column: str, values: list[object], sampled: int) -> list[DataCheck]:
    strong: dict[str, int] = defaultdict(int)
    weak: dict[str, int] = defaultdict(int)
    non_null = 0
    for v in values:
        if not isinstance(v, str):
            continue
        non_null += 1
        strong_kinds, weak_kinds = classify_strength(v)
        for kind in strong_kinds:
            strong[kind] += 1
        for kind in weak_kinds:
            weak[kind] += 1
    out: list[DataCheck] = []
    for kind in sorted(set(strong) | set(weak)):
        hits = strong[kind] + (weak[kind] if weak[kind] / non_null >= WEAK_RATIO else 0)
        if hits:
            out.append(DataCheck(f"pii:{kind}", f"{table.fqn}.{column}", table.fqn, column, sampled, hits))
    return out


async def _check_table(
    conn: asyncpg.Connection, snap: Snapshot, cfg: DataConfig, table: Table
) -> tuple[list[DataCheck], list[str]]:
    checks: list[DataCheck] = []
    notes: list[str] = []
    qname = qn(table.schema, table.name)
    existing = {c.name for c in table.columns}

    domains: dict[str, list[str]] = {}
    for key, allowed in cfg.domains.items():
        tbl, _, column = key.rpartition(".")
        if tbl != table.fqn:
            continue
        if column in existing:
            domains[column] = allowed
        else:
            notes.append(f"domain {key} skipped: unknown column")

    def sensitive(column: str) -> bool:
        return any(fnmatch.fnmatchcase(f"{table.fqn}.{column}", g) for g in cfg.sensitive_columns)

    # Data minimization: raw values only where PII/domain checks need them; otherwise just an IS NULL flag.
    mode: dict[str, str] = {}
    for c in table.columns:
        if c.name in domains or (c.udt_name in TEXT_TYPES and not sensitive(c.name)):
            mode[c.name] = "raw"
        elif c.nullable:
            mode[c.name] = "null"
    if mode:
        def select_item(c: str, m: str) -> str:
            if m != "raw":
                return f"({qi(c)} IS NULL) AS {qi(c)}"
            # text comparison keeps char(n)/bool/numeric domain columns free of false violations
            return f"{qi(c)}::text AS {qi(c)}" if c in domains else qi(c)

        cols_sql = ", ".join(select_item(c, m) for c, m in mode.items())
        if table.row_estimate > cfg.sample_rows:
            pct = min(100.0, max(0.0001, cfg.sample_rows * 200.0 / table.row_estimate))
            sql = f"SELECT {cols_sql} FROM {qname} TABLESAMPLE SYSTEM ({pct:.4f}) LIMIT {cfg.sample_rows}"
        else:
            sql = f"SELECT {cols_sql} FROM {qname} LIMIT {cfg.sample_rows}"
        try:
            rows = await conn.fetch(sql)
        except Exception as exc:  # noqa: BLE001 - class name only, never the message
            notes.append(f"sample skipped for {table.fqn} ({_error_name(exc)})")
            rows = None
        if rows is not None:
            sampled = len(rows)
            for c in table.columns:
                if c.name not in mode:
                    continue
                obj = f"{table.fqn}.{c.name}"
                values = [r[c.name] for r in rows]
                raw = mode[c.name] == "raw"
                if c.nullable and sampled >= cfg.min_rows_not_null:
                    nulls = sum(1 for v in values if v is None) if raw else sum(1 for v in values if v)
                    checks.append(DataCheck("not_null_candidate", obj, table.fqn, c.name, sampled, nulls))
                if raw and c.udt_name in TEXT_TYPES and not sensitive(c.name):
                    checks.extend(_pii_checks(table, c.name, values, sampled))
                if c.name in domains:
                    allowed = domains[c.name]
                    bad = sum(1 for v in values if v is not None and str(v) not in allowed)
                    detail = ("allowed: " + ",".join(allowed))[:120]
                    checks.append(DataCheck("domain", obj, table.fqn, c.name, sampled, bad, detail))

    cols = cfg.natural_keys.get(table.fqn)
    if cols:
        unknown = [c for c in cols if c not in existing]
        key = f"{table.fqn}({','.join(cols)})"
        if unknown:
            notes.append(f"natural key {key} skipped: unknown column {unknown[0]}")
        else:
            cols_sql = ", ".join(qi(c) for c in cols)
            try:
                n = await conn.fetchval(
                    f"SELECT count(*) FROM (SELECT 1 FROM {qname} GROUP BY {cols_sql} HAVING count(*) > 1 LIMIT {GROUP_LIMIT}) s"
                )
                checks.append(DataCheck("duplicate_key", key, table.fqn, ",".join(cols), 0, int(n)))
            except Exception as exc:  # noqa: BLE001
                notes.append(f"natural key {','.join(cols)} skipped for {table.fqn} ({_error_name(exc)})")

    declared = {col for f in snap.foreign_keys if f.table_fqn == table.fqn for col in f.columns}
    for c in table.columns:
        if not c.name.endswith("_id") or c.udt_name not in KEY_TYPES or c.name in table.primary_key or c.name in declared:
            continue
        ref = guess_reference(snap, table.schema, c.name[:-3])
        if ref is None or len(ref.primary_key) != 1:
            continue
        try:
            n = await conn.fetchval(
                f"SELECT count(*) FROM (SELECT 1 FROM {qname} c WHERE c.{qi(c.name)} IS NOT NULL "
                f"AND NOT EXISTS (SELECT 1 FROM {qn(ref.schema, ref.name)} r WHERE r.{qi(ref.primary_key[0])} = c.{qi(c.name)}) "
                f"LIMIT {GROUP_LIMIT}) s"
            )
            checks.append(DataCheck("orphan_rows", f"{table.fqn}.{c.name}", table.fqn, c.name, 0, int(n), ref.fqn))
        except Exception as exc:  # noqa: BLE001
            notes.append(f"orphan check {c.name} skipped for {table.fqn} ({_error_name(exc)})")
    return checks, notes
