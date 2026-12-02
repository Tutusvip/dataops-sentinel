"""Declarative client rules from sentinel.yaml (custom_rules). No Python needed."""

from __future__ import annotations

import fnmatch
import re
from collections.abc import Iterator

from sentinel.models import Snapshot, Table
from sentinel.profile.schema import AppliesTo, CustomRule, Profile
from sentinel.rules.base import Hit, col_fqn
from sentinel.rules.layers import layer_of


def _applies(t: Table, scope: AppliesTo, profile: Profile) -> bool:
    if scope.object_type == "table" and t.kind != "table":
        return False
    if scope.object_type == "view" and t.kind not in ("view", "matview"):
        return False
    if scope.db_schema and t.schema != scope.db_schema:
        return False
    if scope.name_glob and not fnmatch.fnmatchcase(t.name, scope.name_glob):
        return False
    if scope.layer:
        layer = layer_of(t.schema, t.name, profile.layers)
        if layer is None or layer.name != scope.layer:
            return False
    return True


def check_custom(rule: CustomRule, snap: Snapshot, profile: Profile) -> Iterator[Hit]:
    pattern = re.compile(rule.name_pattern) if rule.name_pattern else None
    for t in snap.tables:
        if not _applies(t, rule.applies_to, profile):
            continue
        names = {c.name for c in t.columns}
        for column in rule.require_columns:
            if column not in names:
                yield Hit("column", col_fqn(t, column), f"missing required column '{column}'")
        for column in rule.forbid_columns:
            if column in names:
                yield Hit("column", col_fqn(t, column), f"forbidden column '{column}'")
        if pattern is not None and not pattern.fullmatch(t.name):
            yield Hit(t.kind, t.fqn, f"name does not match {rule.name_pattern}")
        if rule.require_comment and not (t.comment or "").strip():
            yield Hit(t.kind, t.fqn, f"{t.kind} has no comment")
