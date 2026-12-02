"""Infer naming conventions and layers from a database snapshot (pure; no I/O)."""

from __future__ import annotations

import re
from collections import Counter
from typing import Any

import yaml

from sentinel.models import Snapshot
from sentinel.profile.loader import profile_from_dict
from sentinel.rules.base import is_plural, to_snake

_SCHEMA_NAME = re.compile(r"^[a-z][a-z0-9_]*$")
_PLURALITY_SHARE = 0.6
_MIN_OBJECTS = 3
_LAYER_SHARE = 0.6
_HUNGARIAN_SHARE = 0.5
_BOOL_SHARE = 0.6


def _comment_safe(text: str) -> str:
    """ASCII-only, single-line text that cannot break out of a YAML comment."""
    return text.encode("ascii", "backslashreplace").decode().replace("\r", "\\r").replace("\n", "\\n")


def _top(counter: Counter[str]) -> tuple[str, int] | None:
    """Most common key, ties broken alphabetically (deterministic)."""
    if not counter:
        return None
    return min(counter.items(), key=lambda kv: (-kv[1], kv[0]))


def _prefix(name: str) -> str | None:
    snake = to_snake(name)
    return snake.split("_", 1)[0] + "_" if "_" in snake else None


def _plurality(snap: Snapshot, data: dict[str, Any], reasons: list[str]) -> None:
    tables = [t for t in snap.tables if t.kind == "table"]
    if len(tables) < _MIN_OBJECTS:
        return
    plural = sum(1 for t in tables if is_plural(to_snake(t.name).split("_")[-1]))
    singular = len(tables) - plural
    if plural / len(tables) >= _PLURALITY_SHARE:
        data.setdefault("naming", {})["table_plurality"] = "plural"
        reasons.append(f"{plural} of {len(tables)} tables are plural -> table_plurality: plural")
    elif singular / len(tables) >= _PLURALITY_SHARE:
        data.setdefault("naming", {})["table_plurality"] = "singular"
        reasons.append(f"{singular} of {len(tables)} tables are singular -> table_plurality: singular")


_TIERS: tuple[tuple[str, ...], ...] = (
    ("raw", "landing", "bronze", "staging", "stg"),
    ("trusted", "silver", "intermediate", "int"),
    ("refined", "gold", "curated", "mart", "marts"),
)
_TIER_OF = {name: i for i, names in enumerate(_TIERS) for name in names}


def _known_tier(schema: str) -> int | None:
    """Tier of a schema whose lowercase name is a known layer name (or starts with '<known>_')."""
    low = schema.lower()
    return _TIER_OF.get(low, _TIER_OF.get(low.split("_", 1)[0]) if "_" in low else None)


def _layers(snap: Snapshot, forbidden: set[str], data: dict[str, Any], reasons: list[str]) -> None:
    by_schema: dict[str, list[str]] = {}
    for t in snap.tables:
        by_schema.setdefault(t.schema, []).append(t.name)
    layers: dict[str, dict[str, Any]] = {}
    tiers: dict[str, int] = {}
    for schema in sorted(by_schema):
        names = by_schema[schema]
        if schema == "public" or not _SCHEMA_NAME.match(schema):
            continue
        top = _top(Counter(p for n in names if (p := _prefix(n))))
        has_prefix = (
            len(names) >= _MIN_OBJECTS
            and top is not None
            and top[0] not in forbidden
            and top[1] / len(names) >= _LAYER_SHARE
        )
        tier = _known_tier(schema)
        if not has_prefix and tier is None:
            continue
        layers[schema] = {"name": schema, "schema": schema, "prefix": [top[0]] if has_prefix and top else [], "reads_from": []}
        if has_prefix and top:
            reasons.append(f"schema {schema}: {top[1]} of {len(names)} objects start with {top[0]} -> layer {schema}")
        else:
            reasons.append(f"schema {schema}: known layer name -> layer {schema}")
        if tier is not None:
            tiers[schema] = tier
    if not layers:
        return
    reads: dict[str, set[str]] = {s: set() for s in layers}
    for d in snap.dependencies:
        src, tgt = d.source.split(".", 1)[0], d.target.split(".", 1)[0]
        if src in layers and tgt in layers and src != tgt:
            reads[src].add(tgt)
    for schema, layer in layers.items():
        found = reads[schema]
        if not found and schema in tiers:
            for earlier in range(tiers[schema] - 1, -1, -1):
                found = {s for s, t in tiers.items() if t == earlier}
                if found:
                    reasons.append(f"schema {schema}: no dependencies seen -> reads_from {', '.join(sorted(found))} (conventional order)")
                    break
        layer["reads_from"] = sorted(found)
    data["layers"] = list(layers.values())


def _hungarian(snap: Snapshot, forbidden: list[str], data: dict[str, Any], reasons: list[str]) -> None:
    tables = [t for t in snap.tables if t.kind == "table"]
    counts: Counter[str] = Counter()
    for t in tables:
        snake = to_snake(t.name)
        hit = next((p for p in forbidden if snake.startswith(p)), None)
        if hit:
            counts[hit] += 1
    total = sum(counts.values())
    if tables and total / len(tables) >= _HUNGARIAN_SHARE:
        prefix = _top(counts)[0]  # type: ignore[index]
        data["rules"] = {"NAM_NO_HUNGARIAN": {"enabled": False}}
        reasons.append(f"{total} of {len(tables)} tables use {prefix} -> NAM_NO_HUNGARIAN disabled")


def _booleans(snap: Snapshot, known: list[str], data: dict[str, Any], reasons: list[str]) -> None:
    bools = [c.name for t in snap.tables for c in t.columns if c.udt_name == "bool"]
    if len(bools) < 3:
        return
    top = _top(Counter(p for n in bools if (p := _prefix(n))))
    if top is None or top[0] in known or top[1] / len(bools) < _BOOL_SHARE:
        return
    data.setdefault("naming", {})["boolean_prefixes"] = [*known, top[0]]
    reasons.append(f"{top[1]} of {len(bools)} boolean columns start with {top[0]} -> naming.boolean_prefixes extended")


def suggest_profile(snap: Snapshot) -> tuple[dict[str, Any], list[str]]:
    """Return (profile data differing from the default, human-readable reasons)."""
    default = profile_from_dict({})
    data: dict[str, Any] = {}
    reasons: list[str] = []
    forbidden = list(default.naming.forbidden_prefixes)
    _plurality(snap, data, reasons)
    _layers(snap, set(forbidden), data, reasons)
    _hungarian(snap, forbidden, data, reasons)
    _booleans(snap, list(default.naming.boolean_prefixes), data, reasons)
    return data, [_comment_safe(r) for r in reasons]


def render_yaml(data: dict[str, Any], reasons: list[str], database: str = "the database") -> str:
    lines = [f"# Suggested by sentinel suggest-profile on {_comment_safe(database)}; review before use."]
    lines += [f"# - {_comment_safe(r)}" for r in reasons] or ["# - no strong conventions detected; using the built-in defaults"]
    lines.append("extends: default")
    body = yaml.safe_dump(data, sort_keys=False, allow_unicode=False) if data else ""
    return "\n".join(lines) + "\n" + body
