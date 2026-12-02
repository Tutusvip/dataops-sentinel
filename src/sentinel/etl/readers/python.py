"""Python/Airflow reader. Files are parsed with `ast` only: user code is never imported or executed.

Passwords are reduced to a boolean; their value is never kept."""

from __future__ import annotations

import ast
import re
import warnings
from pathlib import Path
from urllib.parse import urlsplit

from sentinel.etl.model import EtlConnection, EtlHop, EtlJob, EtlJobEntry, EtlStatement, EtlUnit, EtlWrite
from sentinel.etl.readers.base import ReadResult, register
from sentinel.etl.readers.sql_scripts import _merged_writes
from sentinel.etl.redact import redact_sql
from sentinel.sql.analysis import referenced_tables

_SQL_CALLS = frozenset(
    {"execute", "executemany", "read_sql", "read_sql_query", "read_sql_table", "run", "get_records", "get_first", "get_pandas_df", "text"}
)
_CONNECT_CALLS = frozenset({"create_engine", "connect"})
_SQL_START = re.compile(
    r"\s*(select|insert|update|delete|with|create|drop|alter|truncate|merge|copy|call|begin|grant|revoke|vacuum|analyze|refresh|comment|explain|values|set|do)\b",
    re.IGNORECASE,
)


def _callee(call: ast.Call) -> str:
    f = call.func
    return f.attr if isinstance(f, ast.Attribute) else (f.id if isinstance(f, ast.Name) else "")


def _kwarg(call: ast.Call, *names: str) -> ast.expr | None:
    return next((k.value for k in call.keywords if k.arg in names), None)


def _is_operator_sql(name: str) -> bool:
    return name.endswith("Operator") and ("SQL" in name or name == "PostgresOperator")


def _const_str(node: ast.expr | None) -> str | None:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _module_strings(tree: ast.Module) -> dict[str, str]:
    """Module-level names assigned exactly once, to a str constant."""
    counts: dict[str, int] = {}
    values: dict[str, str] = {}
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign):
            targets = stmt.targets
        elif isinstance(stmt, (ast.AnnAssign, ast.AugAssign)):
            targets = [stmt.target]
        else:
            continue
        for t in targets:
            if isinstance(t, ast.Name):
                counts[t.id] = counts.get(t.id, 0) + 1
                s = _const_str(stmt.value) if isinstance(stmt, (ast.Assign, ast.AnnAssign)) else None
                if s is not None:
                    values[t.id] = s
    return {k: v for k, v in values.items() if counts[k] == 1}


def _dynamic(node: ast.expr) -> bool:
    if isinstance(node, ast.JoinedStr):
        return True
    if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Mod)):
        return any(_const_str(s) is not None or isinstance(s, ast.JoinedStr) for s in (node.left, node.right))
    return isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "format" and _const_str(node.func.value) is not None


def _sql_arg(call: ast.Call, operator: bool) -> ast.expr | None:
    if operator:
        return _kwarg(call, "sql")
    kw = _kwarg(call, "sql", "query", "statement")
    return kw if kw is not None else (call.args[0] if call.args else None)


def _sql_values(node: ast.expr, names: dict[str, str]) -> list[ast.expr | str]:
    if isinstance(node, (ast.List, ast.Tuple)):
        return [v for e in node.elts for v in _sql_values(e, names)]
    if isinstance(node, ast.Name) and node.id in names:
        return [names[node.id]]
    s = _const_str(node)
    return [s] if s is not None else [node]


_CONN_LITERAL_KWARGS = ("dsn", "conninfo", "url")


def _parse_literal(literal: str) -> tuple[str, str, bool] | None:
    """(host, database, has_password) of a URL or a `key=value` conninfo literal; None for anything else."""
    if "://" in literal:
        parts = urlsplit(literal)
        return parts.hostname or "", parts.path.lstrip("/"), bool(parts.password)
    if "=" in literal:
        kv = dict(p.split("=", 1) for p in literal.split() if "=" in p)
        return kv.get("host", ""), kv.get("dbname", kv.get("database", "")), bool(kv.get("password"))
    return None


def _connection(call: ast.Call, name: str, line: int) -> EtlConnection | None:
    host = database = ""
    stored = False
    variable = False
    arg = call.args[0] if call.args else None
    literal = _const_str(arg)
    if literal is not None:
        parsed = _parse_literal(literal)
        if parsed is not None:
            host, database, stored = parsed
        elif name == "connect":
            return None  # e.g. sqlite3.connect("file.db"): not a server connection
    elif arg is not None:
        variable = True
    for kw in call.keywords:
        if kw.arg in ("host", "dbname", "database", "password", "user", "port", *_CONN_LITERAL_KWARGS):
            value = _const_str(kw.value)
            if value is None:
                variable = True
            elif kw.arg in _CONN_LITERAL_KWARGS:
                parsed = _parse_literal(value)
                if parsed is not None:
                    host, database, stored = host or parsed[0], database or parsed[1], stored or parsed[2]
            elif kw.arg == "host":
                host = value
            elif kw.arg in ("dbname", "database"):
                database = value
            elif kw.arg == "password":
                stored = stored or bool(value)
    if name == "connect" and not (host or database or stored or variable):
        return None
    return EtlConnection(f"{name} line {line}", "postgresql", host, database, stored, variable)


def _decorator(fn: ast.FunctionDef | ast.AsyncFunctionDef, target: str) -> ast.expr | None:
    for d in fn.decorator_list:
        base = d.func if isinstance(d, ast.Call) else d
        if isinstance(base, ast.Name) and base.id == target:
            return d
        if isinstance(base, ast.Attribute):
            if base.attr == target:
                return d
            root = base.value  # @task.python, @task.virtualenv ...
            if target == "task" and isinstance(root, ast.Name) and root.id == "task":
                return d
    return None


def _is_true(node: ast.expr | None) -> bool:
    return isinstance(node, ast.Constant) and node.value is True


def _is_none(node: ast.expr | None) -> bool:
    return isinstance(node, ast.Constant) and node.value is None


def _dict_has_failure_signal(d: ast.Dict) -> bool:
    for k, v in zip(d.keys, d.values, strict=True):
        key = _const_str(k)
        if key == "on_failure_callback" and not _is_none(v):
            return True
        if key == "email_on_failure" and _is_true(v):
            return True
    return False


def _has_failure_signal(call: ast.Call, module_dicts: dict[str, ast.Dict]) -> bool:
    cb = _kwarg(call, "on_failure_callback")
    if cb is not None and not _is_none(cb):
        return True
    if _is_true(_kwarg(call, "email_on_failure")):
        return True
    args = _kwarg(call, "default_args")
    if isinstance(args, ast.Name):
        args = module_dicts.get(args.id)
    return isinstance(args, ast.Dict) and _dict_has_failure_signal(args)


def _module_dicts(tree: ast.Module) -> dict[str, ast.Dict]:
    out: dict[str, ast.Dict] = {}
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign) and isinstance(stmt.value, ast.Dict):
            out.update({t.id: stmt.value for t in stmt.targets if isinstance(t, ast.Name)})
    return out


class _Dag:
    """One DAG: tasks and dependencies come from `scope` (a `with DAG(...)` block, an @dag function, or the whole module)."""

    def __init__(self, tree: ast.Module, scope: ast.AST, call: ast.Call, fallback: str, whole: bool) -> None:
        ident = _const_str(call.args[0]) if call.args else _const_str(_kwarg(call, "dag_id"))
        given = bool(call.args) or _kwarg(call, "dag_id") is not None
        self.dynamic = given and ident is None
        self.dag_id = ident or fallback
        self.description = _const_str(_kwarg(call, "description")) or _const_str(_kwarg(call, "doc_md")) or ""
        self.on_failure = _has_failure_signal(call, _module_dicts(tree))
        self.scope = scope
        self.whole = whole
        self.tasks: list[str] = []
        self.vars: dict[str, str] = {}
        self.fn_tasks: dict[str, str] = {}
        self.hops: list[tuple[str, str]] = []
        self._seen: set[tuple[str, str]] = set()
        self._scan_defs(tree)
        self._scan_tasks()
        self._scan_deps()

    def _scan_defs(self, tree: ast.Module) -> None:
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and (d := _decorator(node, "task")) is not None:
                tid = _const_str(_kwarg(d, "task_id")) if isinstance(d, ast.Call) else None
                self.fn_tasks[node.name] = tid or node.name

    def _add(self, tid: str) -> None:
        if tid not in self.tasks:
            self.tasks.append(tid)

    def _scan_tasks(self) -> None:
        nodes = list(ast.walk(self.scope))
        for node in nodes:
            if isinstance(node, ast.Call) and (tid := _const_str(_kwarg(node, "task_id"))) is not None:
                self._add(tid)
        used = {n.id for n in nodes if isinstance(n, ast.Name)} | {n.name for n in nodes if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
        for name, tid in self.fn_tasks.items():
            if self.whole or name in used:
                self._add(tid)
        for node in nodes:
            if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call):
                tid = self._task_of(node.value)
                for t in node.targets:
                    if tid and isinstance(t, ast.Name):
                        self.vars[t.id] = tid
            elif isinstance(node, (ast.With, ast.AsyncWith)):
                for item in node.items:
                    if isinstance(item.context_expr, ast.Call) and isinstance(item.optional_vars, ast.Name):
                        if tid := self._task_of(item.context_expr):
                            self.vars[item.optional_vars.id] = tid

    def _task_of(self, call: ast.Call) -> str | None:
        tid = _const_str(_kwarg(call, "task_id"))
        if tid:
            return tid
        return self.fn_tasks.get(call.func.id) if isinstance(call.func, ast.Name) else None

    def _operand(self, node: ast.expr) -> list[str]:
        if isinstance(node, (ast.List, ast.Tuple)):
            return [t for e in node.elts for t in self._operand(e)]
        if isinstance(node, ast.Name):
            if node.id in self.vars:
                return [self.vars[node.id]]
            return [self.fn_tasks[node.id]] if node.id in self.fn_tasks else []
        if isinstance(node, ast.Call):
            tid = self._task_of(node)
            return [tid] if tid else []
        if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.RShift, ast.LShift)):
            return self._chain(node)
        return []

    def _link(self, up: list[str], down: list[str]) -> None:
        for a in up:
            for b in down:
                if (a, b) not in self._seen:
                    self._seen.add((a, b))
                    self.hops.append((a, b))

    def _chain(self, node: ast.BinOp) -> list[str]:
        """Walk the left spine iteratively: `a >> b >> c ...` can be thousands of operators deep."""
        spine: list[ast.BinOp] = []
        cur: ast.expr = node
        while isinstance(cur, ast.BinOp) and isinstance(cur.op, (ast.RShift, ast.LShift)):
            spine.append(cur)
            cur = cur.left
        left = self._operand(cur)
        for n in reversed(spine):
            right = self._operand(n.right)
            if isinstance(n.op, ast.RShift):
                self._link(left, right)
            else:
                self._link(right, left)
            left = right
        return left

    def _scan_deps(self) -> None:
        for node in ast.walk(self.scope):
            if not isinstance(node, ast.Expr):
                continue
            v = node.value
            if isinstance(v, ast.BinOp) and isinstance(v.op, (ast.RShift, ast.LShift)):
                self._chain(v)
            elif isinstance(v, ast.Call) and isinstance(v.func, ast.Attribute) and v.func.attr in ("set_downstream", "set_upstream") and v.args:
                me, other = self._operand(v.func.value), self._operand(v.args[0])
                if v.func.attr == "set_downstream":
                    self._link(me, other)
                else:
                    self._link(other, me)


def _find_dags(tree: ast.Module) -> list[_Dag]:
    """Every DAG of the module. With several, each `with DAG(...)` block / @dag function is its own scope."""
    parents: dict[int, ast.AST] = {}
    for node in ast.walk(tree):
        for child in ast.iter_child_nodes(node):
            parents[id(child)] = node
    found: list[tuple[ast.Call, ast.AST | None, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and _callee(node) == "DAG":
            item = parents.get(id(node))
            block = parents.get(id(item)) if isinstance(item, ast.withitem) else None
            found.append((node, block if isinstance(block, (ast.With, ast.AsyncWith)) else None, ""))
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and (d := _decorator(node, "dag")) is not None:
            found.append((d if isinstance(d, ast.Call) else ast.Call(func=d, args=[], keywords=[]), node, node.name))
    single = len(found) == 1
    return [_Dag(tree, tree if single or scope is None else scope, call, fallback, single or scope is None) for call, scope, fallback in found]


def _parse(text: str) -> ast.Module:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return ast.parse(text)


class PythonReader:
    name = "python"
    patterns = ("*.py",)

    def read(self, path: Path, rel: str, folder_layer: str | None) -> ReadResult:
        text = path.read_text(encoding="utf-8-sig", errors="replace")
        try:
            return self._analyze(_parse(text), path, rel, folder_layer)
        except (SyntaxError, ValueError, RecursionError, MemoryError):
            return EtlUnit(rel, "python", path.stem, "", folder_layer, notes=("python unparseable",))

    @staticmethod
    def _analyze(tree: ast.Module, path: Path, rel: str, folder_layer: str | None) -> ReadResult:
        names = _module_strings(tree)
        statements: list[EtlStatement] = []
        connections: list[EtlConnection] = []
        notes: list[str] = []
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func, line = _callee(node), node.lineno
            if func in _CONNECT_CALLS and (conn := _connection(node, func, line)) is not None:
                connections.append(conn)
            operator = _is_operator_sql(func)
            if func not in _SQL_CALLS and not operator:
                continue
            arg = _sql_arg(node, operator)
            if arg is None:
                continue
            for value in _sql_values(arg, names):
                if isinstance(value, str):
                    if value.strip().lower().endswith(".sql"):
                        notes.append(f"sql file reference {value.strip()} at line {line} not analyzed")
                    elif _SQL_START.match(value):
                        statements.append(EtlStatement(redact_sql(value), f"{func} line {line}", "exec"))
                elif _dynamic(value):
                    notes.append(f"dynamic SQL at line {line} not analyzed")
        dags = _find_dags(tree)
        if any(d.dynamic for d in dags):
            notes.append("dynamic DAG id not analyzed")
        out: list[EtlUnit | EtlJob] = []
        if statements or connections or notes:
            sqls = [s.sql for s in statements]
            written = _merged_writes(sqls)
            reads = sorted({t for s in sqls for t in referenced_tables(s)} - set(written))
            doc = (ast.get_docstring(tree) or "").strip().splitlines()
            out.append(
                EtlUnit(
                    path=rel,
                    kind="python",
                    name=path.stem,
                    description=doc[0] if doc else "",
                    folder_layer=folder_layer,
                    connections=tuple(connections),
                    reads=tuple(reads),
                    writes=tuple(EtlWrite(t, m, "script") for t, m in written.items()),
                    statements=tuple(statements),
                    notes=tuple(dict.fromkeys(notes)),
                )
            )
        multi = len(dags) > 1  # one object id per DAG: "<path>#<dag_id>" only when a file defines several
        out.extend(
            EtlJob(
                path=f"{rel}#{dag.dag_id or i}" if multi else rel,
                name=dag.dag_id or path.stem,
                description=dag.description,
                folder_layer=folder_layer,
                entries=tuple(EtlJobEntry(t, "other", "", None) for t in dag.tasks),
                hops=tuple(EtlHop(a, b, "success", True) for a, b in dag.hops),
                has_logging=True,
                kind="airflow",
                on_failure=dag.on_failure,
            )
            for i, dag in enumerate(dags, 1)
        )
        if not out:
            return None
        return out[0] if len(out) == 1 else tuple(out)


register(PythonReader())
