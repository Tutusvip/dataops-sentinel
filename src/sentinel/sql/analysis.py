"""Static SQL analysis with sqlglot (PostgreSQL dialect). Pure: no I/O."""

from __future__ import annotations

import logging
import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from functools import lru_cache

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError

logging.getLogger("sqlglot").setLevel(logging.ERROR)

_COMPARISONS = (exp.EQ, exp.NEQ, exp.GT, exp.GTE, exp.LT, exp.LTE, exp.Like, exp.ILike)
_DESTRUCTIVE = (exp.Drop, exp.TruncateTable, exp.Alter)
_ORDER = (
    "QRY_UPDATE_DELETE_NO_WHERE",
    "QRY_DESTRUCTIVE_DDL",
    "QRY_SELECT_STAR",
    "QRY_IMPLICIT_JOIN",
    "QRY_NOT_IN_SUBQUERY",
    "QRY_FUNCTION_ON_INDEXED_COLUMN",
    "QRY_LARGE_OFFSET",
)


@dataclass(frozen=True)
class Issue:
    rule_id: str
    message: str


@dataclass(frozen=True)
class Parsed:
    statements: tuple[exp.Expression, ...]
    error: str | None


def _ascii(text: str) -> str:
    return text.encode("ascii", "replace").decode("ascii")


def _error_detail(exc: SqlglotError) -> str:
    """Error class plus line/col when sqlglot gives them; never its internal description text."""
    detail = type(exc).__name__
    errors = getattr(exc, "errors", None) or []
    first = errors[0] if errors and isinstance(errors[0], dict) else {}
    if first.get("line") is not None and first.get("col") is not None:
        detail += f", line {first['line']}, col {first['col']}"
    return detail


@lru_cache(maxsize=512)
def parse_sql(sql: str) -> Parsed:
    try:
        statements = tuple(s for s in sqlglot.parse(sql, dialect="postgres") if s is not None)
    except SqlglotError as e:
        return Parsed((), _ascii(_error_detail(e)))
    except Exception as e:  # noqa: BLE001  RecursionError and any other sqlglot failure
        return Parsed((), type(e).__name__)
    if not statements:
        return Parsed((), "empty statement")
    return Parsed(statements, None)


def _ident(node: exp.Expression | None) -> str:
    if node is None:
        return ""
    if isinstance(node, exp.Identifier):
        return node.this if node.quoted else node.this.lower()
    return node.name.lower()


def _table_name(t: exp.Table) -> str:
    name = _ident(t.this)
    schema = _ident(t.args.get("db"))
    return f"{schema}.{name}" if schema else name


def _tables(stmt: exp.Expression) -> Iterator[exp.Table]:
    ctes = {_ident(c.args["alias"].this) for c in stmt.find_all(exp.CTE) if c.args.get("alias") and c.alias}
    for t in stmt.find_all(exp.Table):
        if not t.name or isinstance(t.parent, exp.UserDefinedFunction):  # CREATE FUNCTION/PROCEDURE name
            continue
        if not t.args.get("db") and t.name.lower() in ctes:
            continue
        yield t


def referenced_tables(sql: str) -> set[str]:
    out: set[str] = set()
    for stmt in parse_sql(sql).statements:
        out.update(_table_name(t) for t in _tables(stmt))
    return out


def _write_targets(stmt: exp.Expression) -> list[tuple[str, str]]:
    targets: list[exp.Expression | None]
    if isinstance(stmt, exp.Insert):
        conflict = stmt.args.get("conflict")
        action = str(conflict.args.get("action") or "").upper() if conflict is not None else ""
        targets, mode = [stmt.this], "upsert" if "UPDATE" in action else "insert"
    elif isinstance(stmt, exp.Update):
        targets, mode = [stmt.this], "update"
    elif isinstance(stmt, exp.Delete):
        targets, mode = [stmt.this], "delete"
    elif isinstance(stmt, exp.Merge):
        targets, mode = [stmt.this], "merge"
    elif isinstance(stmt, exp.TruncateTable):
        targets, mode = list(stmt.expressions or []), "truncate"
    elif isinstance(stmt, exp.Create) and str(stmt.args.get("kind") or "").upper() == "TABLE" and stmt.expression is not None:
        targets, mode = [stmt.this], "insert"
    else:
        return []
    out: list[tuple[str, str]] = []
    for target in targets:
        if isinstance(target, exp.Schema):  # INSERT INTO t (cols) / CREATE TABLE t (cols)
            target = target.this
        if isinstance(target, exp.Table) and target.name:
            out.append((_table_name(target), mode))
    return out


def written_tables(sql: str) -> dict[str, str]:
    """Tables written by the SQL and how: insert|upsert|update|delete|merge|truncate|truncate_insert.

    INSERT ... ON CONFLICT DO UPDATE is `upsert` (DO NOTHING stays `insert`); a multi-table TRUNCATE
    records every table. Merging is order-insensitive for TRUNCATE + INSERT: either order on the same
    table yields `truncate_insert`; any other repeated pair keeps the last mode seen.
    """
    out: dict[str, str] = {}
    for stmt in parse_sql(sql).statements:
        for table, mode in _write_targets(stmt):
            previous = out.get(table)
            if {previous, mode} == {"truncate", "insert"} or previous == "truncate_insert":
                out[table] = "truncate_insert" if mode in ("insert", "truncate") else mode
            else:
                out[table] = mode
    return out


def _is_system(table: str) -> bool:
    return table.startswith(("pg_", "pg_catalog.", "information_schema.")) or table.split(".")[-1].startswith("pg_")


def is_system_only(sql: str) -> bool:
    """True when the SQL references no relation, or only system relations (catalog/introspection noise)."""
    tables = referenced_tables(sql)
    return not tables or all(_is_system(t) for t in tables)


def one_line(sql: str, limit: int = 60) -> str:
    flat = re.sub(r"\s+", " ", sql).strip().encode("ascii", "replace").decode("ascii")
    return flat if len(flat) <= limit else flat[: limit - 3] + "..."


def _is_select_star(stmt: exp.Expression) -> bool:
    ctes = {_ident(c.args["alias"].this) for c in stmt.find_all(exp.CTE) if c.args.get("alias") and c.alias}
    for star in stmt.find_all(exp.Star):
        parent = star.parent
        if not isinstance(parent, (exp.Select, exp.Column)):
            continue
        if star.find_ancestor(exp.Exists, exp.Count) is not None:
            continue
        if isinstance(parent, exp.Column):
            if _ident(parent.args.get("table")) in ctes:
                continue  # cte.* only re-exposes what the CTE already lists explicitly
            if isinstance(parent.parent, exp.Func):
                continue  # row_to_json(t.*) and friends take a whole row, not a column list
        return True
    return False


def _has_implicit_join(stmt: exp.Expression) -> bool:
    for select in stmt.find_all(exp.Select):
        for j in select.args.get("joins") or []:
            if j.args.get("on") or j.args.get("using") or j.args.get("kind") or j.args.get("method"):
                continue
            if isinstance(j.this, (exp.Lateral, exp.Unnest)):
                continue
            return True
    return False


def _has_not_in_subquery(stmt: exp.Expression) -> bool:
    for n in stmt.find_all(exp.Not):
        inner = n.this
        while isinstance(inner, exp.Paren):
            inner = inner.this
        if isinstance(inner, exp.In) and inner.args.get("query"):
            return True
    return False


def _large_offset(stmt: exp.Expression, limit: int) -> int | None:
    for off in stmt.find_all(exp.Offset):
        lit = off.expression
        if isinstance(lit, exp.Literal) and not lit.is_string:
            try:
                n = int(lit.this)
            except ValueError:
                continue
            if n > limit:
                return n
    return None


def _function_name(fn: exp.Func) -> str:
    if isinstance(fn, exp.Anonymous):
        return str(fn.this).lower()
    return fn.sql_name().lower()


def _function_on_indexed(stmt: exp.Expression, indexed: Mapping[str, frozenset[str]]) -> str | None:
    tables = list(_tables(stmt))
    if not tables:
        return None
    alias_map: dict[str, str] = {}
    for t in tables:
        full = _table_name(t)
        if "." not in full:
            matches = [k for k in indexed if k.split(".", 1)[-1] == full]
            if len(matches) == 1:
                full = matches[0]
        alias = t.args.get("alias")
        alias_map[_ident(alias.this) if alias is not None else _ident(t.this)] = full
        alias_map[_table_name(t)] = full
        alias_map[full] = full
    distinct = set(alias_map.values())
    for where in stmt.find_all(exp.Where):
        for cmp in where.find_all(*_COMPARISONS):
            for side in (cmp.this, cmp.expression):
                if not isinstance(side, exp.Func):
                    continue
                for column in side.find_all(exp.Column):
                    qualifier = _ident(column.args.get("table"))
                    if qualifier:
                        target = alias_map.get(qualifier)
                    else:
                        target = next(iter(distinct)) if len(distinct) == 1 else None
                    name = _ident(column.this)
                    if target and name in indexed.get(target, frozenset()):
                        msg = f"function {_function_name(side)}() on indexed column {target}.{name} prevents index use"
                        return _ascii(msg)[:90]
    return None


def analyze(
    sql: str,
    *,
    indexed: Mapping[str, frozenset[str]] | None = None,
    large_offset: int = 1000,
    allow_truncate_reload: bool = False,
) -> list[Issue]:
    """Static findings. With allow_truncate_reload, a TRUNCATE whose every table the same SQL also INSERTs into is not destructive."""
    parsed = parse_sql(sql)
    if parsed.error is not None:
        return [Issue("QRY_UNPARSEABLE", _ascii(f"cannot parse SQL ({parsed.error}); check syntax")[:90])]
    found: dict[str, str] = {}
    inserted: set[str] = set()
    if allow_truncate_reload:
        inserted = {t for st in parsed.statements for t, mode in _write_targets(st) if mode in ("insert", "upsert")}

    def add(rule_id: str, message: str) -> None:
        found.setdefault(rule_id, message)

    for s in parsed.statements:
        if isinstance(s, exp.Command):
            continue
        if isinstance(s, (exp.Update, exp.Delete)) and not s.args.get("where"):
            add("QRY_UPDATE_DELETE_NO_WHERE", "UPDATE/DELETE without WHERE affects every row")
        if isinstance(s, _DESTRUCTIVE) and not (
            isinstance(s, exp.TruncateTable) and inserted and all(t in inserted for t, _ in _write_targets(s))
        ):
            add("QRY_DESTRUCTIVE_DDL", "destructive DDL (DROP/TRUNCATE/ALTER) in code")
        if _is_select_star(s):
            add("QRY_SELECT_STAR", "SELECT * breaks when columns change")
        if _has_implicit_join(s):
            add("QRY_IMPLICIT_JOIN", "comma join; use explicit JOIN ... ON")
        if _has_not_in_subquery(s):
            add("QRY_NOT_IN_SUBQUERY", "NOT IN (subquery) misbehaves with NULLs; use NOT EXISTS")
        if indexed:
            msg = _function_on_indexed(s, indexed)
            if msg:
                add("QRY_FUNCTION_ON_INDEXED_COLUMN", msg)
        n = _large_offset(s, large_offset)
        if n is not None:
            add("QRY_LARGE_OFFSET", f"OFFSET {n} scans and discards rows; use keyset pagination")
    return [Issue(r, found[r]) for r in _ORDER if r in found]
