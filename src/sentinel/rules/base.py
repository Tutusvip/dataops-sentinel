"""Rule registry and SQL-generation helpers shared by every rule module."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import NamedTuple

from sentinel.models import Category, Severity, Snapshot, Table
from sentinel.profile.schema import Profile
from sentinel.rules.reserved import RESERVED_WORDS


class Hit(NamedTuple):
    object_type: str
    object_name: str
    message: str
    fix_sql: str | None = None


CheckFn = Callable[[Snapshot, Profile], Iterator[Hit]]


@dataclass(frozen=True)
class RuleSpec:
    id: str
    category: Category
    severity: Severity
    rationale: str
    check: CheckFn


REGISTRY: dict[str, RuleSpec] = {}


class DuplicateRuleError(ValueError):
    """Raised when a rule id is registered twice."""


def _is_builtin(module: str) -> bool:
    return module == "sentinel.rules" or module.startswith("sentinel.rules.")


def builtin_rules() -> list[RuleSpec]:
    return [spec for spec in REGISTRY.values() if _is_builtin(spec.check.__module__)]


def active_rules(profile: Profile) -> list[RuleSpec]:
    """Built-in rules plus the rules of the plugins this profile enables (and no other plugin's)."""
    plugins = tuple(profile.plugins)

    def enabled(module: str) -> bool:
        return _is_builtin(module) or any(module == p or module.startswith(p + ".") for p in plugins)

    return [spec for spec in REGISTRY.values() if enabled(spec.check.__module__)]


def rule(id: str, category: Category, severity: Severity, rationale: str) -> Callable[[CheckFn], CheckFn]:
    def register(fn: CheckFn) -> CheckFn:
        if id in REGISTRY:
            raise DuplicateRuleError(f"duplicate rule id {id}")
        REGISTRY[id] = RuleSpec(id, category, severity, rationale, fn)
        return fn

    return register


_PLAIN_IDENTIFIER = re.compile(r"^[a-z_][a-z0-9_]*$")


def qi(name: str) -> str:
    """Quote an identifier only when PostgreSQL requires it."""
    if _PLAIN_IDENTIFIER.match(name) and name not in RESERVED_WORDS:
        return name
    return '"' + name.replace('"', '""') + '"'


def qn(schema: str, name: str) -> str:
    return f"{qi(schema)}.{qi(name)}"


def to_snake(name: str) -> str:
    s = re.sub(r"[^0-9a-zA-Z]+", "_", name)
    s = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", s)
    s = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1_\2", s)
    s = re.sub(r"_+", "_", s).strip("_").lower()
    return s or "renamed"


def is_plural(word: str) -> bool:
    return word.endswith("s") and not word.endswith(("ss", "us", "is"))


def singular(word: str) -> str:
    if word.endswith("ies") and len(word) > 3:
        return word[:-3] + "y"
    if word.endswith("sses"):
        return word[:-2]
    if is_plural(word):
        return word[:-1]
    return word


_ALTER_KW = {"table": "TABLE", "view": "VIEW", "matview": "MATERIALIZED VIEW"}


def alter_kw(table: Table) -> str:
    return _ALTER_KW.get(table.kind, "TABLE")


def rename_table_sql(table: Table, new_name: str) -> str:
    return f"ALTER {alter_kw(table)} {qn(table.schema, table.name)} RENAME TO {qi(new_name)};"


def rename_column_sql(table: Table, old: str, new: str) -> str:
    return f"ALTER {alter_kw(table)} {qn(table.schema, table.name)} RENAME COLUMN {qi(old)} TO {qi(new)};"


def col_fqn(table: Table, column: str) -> str:
    return f"{table.fqn}.{column}"
