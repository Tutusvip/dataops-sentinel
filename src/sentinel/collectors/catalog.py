"""Read-only catalog queries that build an immutable Snapshot of the audited database."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Sequence

import asyncpg

from sentinel.collectors.acl import parse_acl
from sentinel.errors import describe_error
from sentinel.models import (
    SENTINEL_MARKER,
    Column,
    Dependency,
    ForeignKey,
    Grant,
    Index,
    QuerySource,
    RoleInfo,
    Snapshot,
    Table,
    TableStats,
)
from sentinel.sql.analysis import is_system_only, referenced_tables

SYSTEM_SCHEMAS = ("pg_catalog", "information_schema")
KINDS = {"r": "table", "p": "table", "v": "view", "m": "matview"}
GRANT_KINDS = {**KINDS, "S": "sequence"}
HIDDEN_QUERY = "<insufficient privilege>"
WORKLOAD_KEYWORDS = frozenset({"SELECT", "WITH", "INSERT", "UPDATE", "DELETE", "MERGE", "VALUES", "TABLE"})
WORKLOAD_SQL_LIMIT = 2000
_LEADING_NOISE = re.compile(r"\s+|/\*.*?\*/|--[^\n]*(?:\n|$)", re.S)
_ATOMIC = re.compile(r"^\s*BEGIN\s+ATOMIC\s*(.*?)\s*END\s*;?\s*$", re.S | re.I)
_FIRST_WORD = re.compile(r"[A-Za-z_]+")

RELATIONS_SQL = r"""
SELECT c.oid, n.nspname AS schema, c.relname AS name, c.relkind::text AS relkind,
       obj_description(c.oid, 'pg_class') AS comment,
       GREATEST(c.reltuples, 0)::bigint AS row_estimate
FROM pg_class c
JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE c.relkind IN ('r', 'p', 'v', 'm')
  AND NOT c.relispartition
  AND n.nspname <> ALL($1::text[])
  AND n.nspname NOT LIKE 'pg\_%'
  AND ($2::text[] IS NULL OR n.nspname = ANY($2::text[]))
ORDER BY n.nspname, c.relname
"""

COLUMNS_SQL = """
SELECT a.attrelid AS oid, a.attname AS name,
       format_type(a.atttypid, a.atttypmod) AS data_type,
       t.typname AS udt_name,
       NOT a.attnotnull AS nullable,
       pg_get_expr(d.adbin, d.adrelid) AS default_expr,
       a.attidentity <> '' AS is_identity,
       col_description(a.attrelid, a.attnum) AS comment
FROM pg_attribute a
JOIN pg_type t ON t.oid = a.atttypid
LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
WHERE a.attrelid = ANY($1::oid[]) AND a.attnum > 0 AND NOT a.attisdropped
ORDER BY a.attrelid, a.attnum
"""

PRIMARY_KEYS_SQL = """
SELECT con.conrelid AS oid,
       ARRAY(SELECT a.attname
             FROM unnest(con.conkey) WITH ORDINALITY AS k(attnum, ord)
             JOIN pg_attribute a ON a.attrelid = con.conrelid AND a.attnum = k.attnum
             ORDER BY k.ord) AS cols
FROM pg_constraint con
WHERE con.contype = 'p' AND con.conrelid = ANY($1::oid[])
"""

INDEXES_SQL = """
SELECT i.indrelid AS oid, ic.relname AS name, i.indisunique AS is_unique, i.indisprimary AS is_primary,
       i.indpred IS NOT NULL AS is_partial,
       EXISTS (SELECT 1 FROM pg_constraint c WHERE c.conindid = i.indexrelid AND c.conrelid = i.indrelid
               AND c.contype IN ('p', 'u', 'x')) AS is_constraint,
       pg_get_indexdef(i.indexrelid) AS definition,
       pg_stat_get_numscans(i.indexrelid) AS scans,
       CASE WHEN 0 = ANY (i.indkey::int2[]) THEN ARRAY[]::text[]
            ELSE ARRAY(SELECT a.attname::text
                       FROM unnest(i.indkey::int2[]) WITH ORDINALITY AS k(attnum, ord)
                       JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = k.attnum
                       WHERE k.ord <= i.indnkeyatts
                       ORDER BY k.ord)
       END AS cols
FROM pg_index i
JOIN pg_class ic ON ic.oid = i.indexrelid
WHERE i.indrelid = ANY($1::oid[])
ORDER BY ic.relname
"""

FOREIGN_KEYS_SQL = """
SELECT con.conrelid AS oid, con.conname AS name, rn.nspname AS ref_schema, rc.relname AS ref_table,
       ARRAY(SELECT a.attname FROM unnest(con.conkey) WITH ORDINALITY AS k(attnum, ord)
             JOIN pg_attribute a ON a.attrelid = con.conrelid AND a.attnum = k.attnum
             ORDER BY k.ord) AS cols,
       ARRAY(SELECT a.attname FROM unnest(con.confkey) WITH ORDINALITY AS k(attnum, ord)
             JOIN pg_attribute a ON a.attrelid = con.confrelid AND a.attnum = k.attnum
             ORDER BY k.ord) AS ref_cols
FROM pg_constraint con
JOIN pg_class rc ON rc.oid = con.confrelid
JOIN pg_namespace rn ON rn.oid = rc.relnamespace
WHERE con.contype = 'f' AND con.conrelid = ANY($1::oid[])
ORDER BY con.conname
"""

DEPENDENCIES_SQL = """
SELECT DISTINCT vn.nspname AS src_schema, v.relname AS src_name, tn.nspname AS tgt_schema, t.relname AS tgt_name
FROM pg_depend d
JOIN pg_rewrite r ON r.oid = d.objid
JOIN pg_class v ON v.oid = r.ev_class
JOIN pg_namespace vn ON vn.oid = v.relnamespace
JOIN pg_class t ON t.oid = d.refobjid
JOIN pg_namespace tn ON tn.oid = t.relnamespace
WHERE d.classid = 'pg_rewrite'::regclass
  AND d.refclassid = 'pg_class'::regclass
  AND d.deptype = 'n'
  AND v.oid <> t.oid
  AND t.relkind IN ('r', 'p', 'v', 'm')
  AND v.oid = ANY($1::oid[])
ORDER BY 1, 2, 3, 4
"""

VIEW_DEFS_SQL = """
SELECT n.nspname AS schema, c.relname AS name, pg_get_viewdef(c.oid) AS sql
FROM pg_class c
JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE c.relkind IN ('v', 'm') AND c.oid = ANY($1::oid[])
ORDER BY 1, 2
"""

_SQLBODY_PG14 = "CASE WHEN p.prosqlbody IS NOT NULL THEN pg_get_function_sqlbody(p.oid) END"
_SQLBODY_LEGACY = "NULL::text"  # PostgreSQL 13 has no prosqlbody column

_FUNCTIONS_TEMPLATE = r"""
SELECT p.oid, n.nspname AS schema, p.proname AS name, p.prosrc AS body,
       {sqlbody} AS sqlbody
FROM pg_proc p
JOIN pg_namespace n ON n.oid = p.pronamespace
JOIN pg_language l ON l.oid = p.prolang
WHERE l.lanname = 'sql'
  AND p.prokind IN ('f', 'p')
  AND n.nspname <> ALL($1::text[])
  AND n.nspname NOT LIKE 'pg\_%'
  AND ($2::text[] IS NULL OR n.nspname = ANY($2::text[]))
  AND NOT EXISTS (
      SELECT 1 FROM pg_depend d
      WHERE d.classid = 'pg_proc'::regclass AND d.objid = p.oid AND d.deptype = 'e'
  )
ORDER BY 2, 3
"""
FUNCTIONS_SQL = _FUNCTIONS_TEMPLATE.replace("{sqlbody}", _SQLBODY_PG14)
FUNCTIONS_SQL_LEGACY = _FUNCTIONS_TEMPLATE.replace("{sqlbody}", _SQLBODY_LEGACY)


FUNCTION_DEPS_SQL = """
SELECT DISTINCT fn.nspname AS src_schema, p.proname AS src_name, tn.nspname AS tgt_schema, t.relname AS tgt_name
FROM pg_depend d
JOIN pg_proc p ON p.oid = d.objid
JOIN pg_namespace fn ON fn.oid = p.pronamespace
JOIN pg_class t ON t.oid = d.refobjid
JOIN pg_namespace tn ON tn.oid = t.relnamespace
WHERE d.classid = 'pg_proc'::regclass AND d.refclassid = 'pg_class'::regclass
  AND t.relkind IN ('r', 'p', 'v', 'm') AND p.oid = ANY($1::oid[])
UNION
SELECT DISTINCT vn.nspname, v.relname, pn.nspname, p.proname
FROM pg_depend d
JOIN pg_rewrite r ON r.oid = d.objid
JOIN pg_class v ON v.oid = r.ev_class
JOIN pg_namespace vn ON vn.oid = v.relnamespace
JOIN pg_proc p ON p.oid = d.refobjid
JOIN pg_namespace pn ON pn.oid = p.pronamespace
WHERE d.classid = 'pg_rewrite'::regclass AND d.refclassid = 'pg_proc'::regclass
  AND v.oid = ANY($2::oid[]) AND p.oid = ANY($1::oid[])
"""

WORKLOAD_SQL = """
SELECT s.queryid::text AS queryid, s.query, s.calls, s.total_exec_time, s.mean_exec_time
FROM pg_stat_statements s
WHERE s.dbid = (SELECT oid FROM pg_database WHERE datname = current_database())
ORDER BY s.total_exec_time DESC
LIMIT $1
"""

GRANTS_SQL = """
SELECT n.nspname AS schema, c.relname AS name, c.relkind::text AS relkind, array_to_string(c.relacl, ',') AS acl
FROM pg_class c
JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE c.oid = ANY($1::oid[]) AND c.relacl IS NOT NULL
"""

ROLES_SQL = "SELECT rolname, rolsuper, rolcanlogin FROM pg_roles WHERE rolname !~ '^pg_' ORDER BY 1"

TABLE_STATS_SQL = """
SELECT s.relid AS oid, s.n_live_tup, s.n_dead_tup, s.n_mod_since_analyze,
       GREATEST(s.last_analyze, s.last_autoanalyze) AS last_analyze
FROM pg_stat_all_tables s
WHERE s.relid = ANY($1::oid[])
"""


async def collect_snapshot(
    conn: asyncpg.Connection,
    *,
    schemas: list[str] | None = None,
    ignore_schemas: Sequence[str] = (),
    workload_top_n: int = 50,
) -> Snapshot:
    excluded = [*SYSTEM_SCHEMAS, *ignore_schemas]
    database = await conn.fetchval("SELECT current_database()")
    relations = await conn.fetch(RELATIONS_SQL, excluded, schemas)
    oids = [r["oid"] for r in relations]

    columns: dict[int, list[Column]] = defaultdict(list)
    for r in await conn.fetch(COLUMNS_SQL, oids):
        columns[r["oid"]].append(
            Column(
                name=r["name"],
                data_type=r["data_type"],
                udt_name=r["udt_name"],
                nullable=r["nullable"],
                default=r["default_expr"],
                is_identity=r["is_identity"],
                comment=r["comment"],
            )
        )
    primary_keys = {r["oid"]: tuple(r["cols"]) for r in await conn.fetch(PRIMARY_KEYS_SQL, oids)}

    by_oid: dict[int, Table] = {}
    for r in relations:
        by_oid[r["oid"]] = Table(
            schema=r["schema"],
            name=r["name"],
            kind=KINDS[r["relkind"]],
            columns=tuple(columns[r["oid"]]),
            primary_key=primary_keys.get(r["oid"], ()),
            comment=r["comment"],
            row_estimate=int(r["row_estimate"]),
            is_partitioned=r["relkind"] == "p",
        )

    indexes = tuple(
        Index(
            schema=by_oid[r["oid"]].schema,
            table=by_oid[r["oid"]].name,
            name=r["name"],
            columns=tuple(r["cols"]),
            is_unique=r["is_unique"],
            is_primary=r["is_primary"],
            is_partial=r["is_partial"],
            is_constraint=r["is_constraint"],
            scans=r["scans"],
            definition=r["definition"],
        )
        for r in await conn.fetch(INDEXES_SQL, oids)
    )
    foreign_keys = tuple(
        ForeignKey(
            schema=by_oid[r["oid"]].schema,
            table=by_oid[r["oid"]].name,
            name=r["name"],
            columns=tuple(r["cols"]),
            ref_schema=r["ref_schema"],
            ref_table=r["ref_table"],
            ref_columns=tuple(r["ref_cols"]),
        )
        for r in await conn.fetch(FOREIGN_KEYS_SQL, oids)
    )
    dependencies = tuple(
        Dependency(source=f"{r['src_schema']}.{r['src_name']}", target=f"{r['tgt_schema']}.{r['tgt_name']}")
        for r in await conn.fetch(DEPENDENCIES_SQL, oids)
    )

    view_oids = [oid for oid, t in by_oid.items() if t.kind in ("view", "matview")]
    queries: list[QuerySource] = [
        QuerySource("view", f"{r['schema']}.{r['name']}", r["sql"]) for r in await conn.fetch(VIEW_DEFS_SQL, oids)
    ]
    functions_sql = FUNCTIONS_SQL if conn.get_server_version().major >= 14 else FUNCTIONS_SQL_LEGACY
    functions = await conn.fetch(functions_sql, excluded, schemas)
    seen_functions: set[str] = set()
    function_bodies: list[tuple[str, str]] = []
    for r in functions:
        fqn = f"{r['schema']}.{r['name']}"
        # SQL-standard bodies (PG14+ BEGIN ATOMIC) leave prosrc empty; the parsed body is read back instead
        body = r["body"] if (r["body"] or "").strip() else _unwrap_atomic(r["sqlbody"] or "")
        if fqn in seen_functions or not body.strip():
            continue
        seen_functions.add(fqn)
        function_bodies.append((fqn, body))
        queries.append(QuerySource("function", fqn, body))

    edges: dict[tuple[str, str], None] = {(d.source, d.target): None for d in dependencies}
    function_oids = [r["oid"] for r in functions]
    function_deps = sorted(
        await conn.fetch(FUNCTION_DEPS_SQL, function_oids, view_oids),
        key=lambda r: (r["src_schema"], r["src_name"], r["tgt_schema"], r["tgt_name"]),
    )
    for r in function_deps:
        edges.setdefault((f"{r['src_schema']}.{r['src_name']}", f"{r['tgt_schema']}.{r['tgt_name']}"), None)
    table_fqns = {t.fqn for t in by_oid.values()}
    by_bare: dict[str, list[str]] = defaultdict(list)
    for fqn in table_fqns:
        by_bare[fqn.split(".", 1)[1]].append(fqn)
    for fqn, body in function_bodies:
        for ref in sorted(referenced_tables(body)):
            if ref in table_fqns:
                edges.setdefault((fqn, ref), None)
            elif "." not in ref and len(by_bare.get(ref, [])) == 1:
                edges.setdefault((fqn, by_bare[ref][0]), None)
    dependencies = tuple(Dependency(source=a, target=b) for a, b in edges)

    workload, notes = await _collect_workload(conn, workload_top_n)
    queries.extend(workload)

    grants: tuple[Grant, ...] = ()
    try:
        grants = tuple(
            Grant(f"{r['schema']}.{r['name']}", GRANT_KINDS.get(r["relkind"], r["relkind"]), grantee, privs)
            for r in await conn.fetch(GRANTS_SQL, oids)
            for grantee, privs in parse_acl(r["acl"] or "")
        )
    except asyncpg.PostgresError as exc:
        notes.append(f"grants unavailable ({describe_error(exc)})")
    roles: tuple[RoleInfo, ...] = ()
    try:
        roles = tuple(RoleInfo(r["rolname"], r["rolsuper"], r["rolcanlogin"]) for r in await conn.fetch(ROLES_SQL))
    except asyncpg.PostgresError as exc:
        notes.append(f"roles unavailable ({describe_error(exc)})")
    table_oids = [oid for oid, t in by_oid.items() if t.kind == "table"]
    table_stats: tuple[TableStats, ...] = ()
    try:
        table_stats = tuple(
            TableStats(
                by_oid[r["oid"]].fqn,
                int(r["n_live_tup"]),
                int(r["n_dead_tup"]),
                int(r["n_mod_since_analyze"]),
                r["last_analyze"].isoformat() if r["last_analyze"] else None,
            )
            for r in await conn.fetch(TABLE_STATS_SQL, table_oids)
        )
    except asyncpg.PostgresError as exc:
        notes.append(f"table stats unavailable ({describe_error(exc)})")
    return Snapshot(
        database,
        tuple(by_oid.values()),
        indexes,
        foreign_keys,
        dependencies,
        queries=tuple(queries),
        grants=grants,
        roles=roles,
        table_stats=table_stats,
        notes=tuple(notes),
    )


def _unwrap_atomic(sqlbody: str) -> str:
    """Strip the BEGIN ATOMIC ... END wrapper pg_get_function_sqlbody adds, leaving plain statements."""
    m = _ATOMIC.match(sqlbody)
    return m.group(1) if m else sqlbody


def first_keyword(sql: str) -> str:
    """Upper-cased first keyword of a statement, after leading whitespace and comments."""
    pos = 0
    while (m := _LEADING_NOISE.match(sql, pos)) is not None and m.end() > pos:
        pos = m.end()
    word = _FIRST_WORD.match(sql, pos)
    return word.group().upper() if word else ""


async def _collect_workload(conn: asyncpg.Connection, top_n: int) -> tuple[list[QuerySource], list[str]]:
    if top_n <= 0:
        return [], []
    if await conn.fetchval("SELECT 1 FROM pg_extension WHERE extname = 'pg_stat_statements'") is None:
        return [], ["pg_stat_statements not installed; workload rules skipped"]
    try:
        rows = await conn.fetch(WORKLOAD_SQL, top_n)
    except asyncpg.PostgresError as exc:
        return [], [f"pg_stat_statements unavailable ({describe_error(exc)}); workload rules skipped"]
    merged: dict[str, list] = {}  # queryid -> [query, calls, total_ms]; same id can repeat per user/toplevel
    hidden = utility = 0
    for r in rows:
        if r["query"] == HIDDEN_QUERY:
            hidden += 1
            continue
        # Utility/DDL text can carry unnormalized literals (e.g. ALTER ROLE ... PASSWORD on PG <= 15): never keep it.
        if first_keyword(r["query"]) not in WORKLOAD_KEYWORDS:
            utility += 1
            continue
        if SENTINEL_MARKER in r["query"] or is_system_only(r["query"]):
            continue
        entry = merged.setdefault(r["queryid"], [r["query"], 0, 0.0])
        entry[1] += int(r["calls"])
        entry[2] += float(r["total_exec_time"])
    sources = [
        QuerySource(
            "workload",
            f"workload:{qid}",
            query[:WORKLOAD_SQL_LIMIT],
            calls=calls,
            total_ms=total,
            mean_ms=total / calls if calls else 0.0,
        )
        for qid, (query, calls, total) in merged.items()
    ]
    notes = [f"{hidden} workload queries hidden by insufficient privilege"] if hidden else []
    if utility:
        notes.append(f"{utility} utility statements ignored in workload")
    return sources, notes
