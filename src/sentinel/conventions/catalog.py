"""Catalog of the naming conventions in use, per layer (and per source in raw), with adherence.

Pure functions over Snapshot + Profile: no I/O, names and types only, never data values.
Adherence is computed only for layers in `conventions.applies_to_layers` and only for aspects
that have a configured standard; everything else is described (variants, counts, examples).
"""

from __future__ import annotations

import json
import re
from collections import defaultdict
from dataclasses import asdict, dataclass, replace
from fnmatch import fnmatchcase
from typing import Any
from pathlib import PurePosixPath, PureWindowsPath

from sentinel.etl.model import EtlProject
from sentinel.models import Column, Snapshot, Table
from sentinel.profile.schema import Concept, ConventionsConfig, Profile, type_family
from sentinel.rules.base import is_plural, to_snake
from sentinel.rules.etl import is_generic_step
from sentinel.rules.layers import layer_of

NO_LAYER = "(none)"
ETL_LAYER = "(etl)"
UNKNOWN_SOURCE = "unknown"
RAW_LAYER = "raw"

ASPECTS = (
    "name_style_columns",
    "name_style_tables",
    "view_prefix",
    "concept_prefix",
    "prefix_type",
    "redundancy",
    "word_separation",
    "table_names",
    "etl_names",
)

_SNAKE = re.compile(r"^[a-z][a-z0-9]*(_[a-z0-9]+)*$")
_LOWER_RUN = re.compile(r"^[a-z][a-z0-9]*$")
_SPECIAL = re.compile(r"[^A-Za-z0-9_]")
_CODE_STYLE = re.compile(r"^[a-z]{1,5}[0-9]*$")
_CONCATENATED_MIN = 13  # lowercase, no separator, at least this many characters
_ALPHA = re.compile(r"^[a-z]+$")
_MIN_WORD = 3
_TOP = 5
_MAX_EXAMPLES = 3


@dataclass(frozen=True)
class Variant:
    label: str
    count: int
    examples: tuple[str, ...]


@dataclass(frozen=True)
class Deviation:
    object: str
    current: str
    suggestion: str | None
    reason: str


@dataclass(frozen=True)
class Adherence:
    ok: int
    total: int
    pct: float
    deviations: tuple[Deviation, ...]


@dataclass(frozen=True)
class AspectResult:
    aspect: str
    layer: str
    source: str  # "" outside raw
    variants: tuple[Variant, ...]
    adherence: Adherence | None


@dataclass(frozen=True)
class Catalog:
    results: tuple[AspectResult, ...]
    sources: tuple[str, ...] = ()  # raw sources found, sorted
    unknown_source_tables: int = 0

    def to_dict(self) -> dict[str, object]:
        return asdict(self)

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), separators=(",", ":"), sort_keys=True)


@dataclass
class _Outcome:
    buckets: dict[str, list[str]]
    ok: int = 0
    total: int = 0
    deviations: list[Deviation] | None = None


# ---------------------------------------------------------------- name helpers


def name_style(name: str) -> str:
    """First match wins: special, crm_suffix, erp_udf, upper, camel, concatenated, snake, other.

    `concatenated` is tested before `snake` because the snake pattern also matches one long
    lowercase word; in the brief's order the label could never be reached.
    """
    if _SPECIAL.search(name):
        return "special"
    if name.endswith("__c"):
        return "crm_suffix"
    if name.startswith("u_"):
        return "erp_udf"
    if name.isupper():
        return "upper"
    if "_" not in name and name != name.lower():
        return "camel"
    if _LOWER_RUN.match(name) and len(name) >= _CONCATENATED_MIN:
        return "concatenated"
    if _SNAKE.match(name):
        return "snake"
    return "other"


def _first_segment_prefix(name: str, sep: str) -> str:
    return name.split(sep, 1)[0] + sep if sep in name else "(none)"


def _longest_prefix(name: str, prefixes: list[str]) -> str | None:
    found = [p for p in prefixes if name.startswith(p)]
    return max(found, key=len) if found else None


def _redundancy(name: str, prefix: str, words: list[str], sep: str) -> tuple[bool, str | None]:
    """(is_redundant, suggested name or None). `prefix` is a prefix of `name`."""
    segs = name[len(prefix) :].split(sep)
    wordset = {w.lower() for w in words}
    first = segs[0].lower()
    flagged = False
    rest = segs
    if first in wordset:
        flagged, rest = True, segs[1:]
    else:
        for w in sorted(wordset, key=lambda x: (-len(x), x)):
            # `dt_datacriacao`: the word opens a longer segment (short words like "id" are too ambiguous)
            if len(w) >= 3 and first.startswith(w) and len(first) - len(w) >= 3:
                flagged, rest = True, [segs[0][len(w) :], *segs[1:]]
                break
    if prefix == "id" + sep and rest and rest[-1].lower() == "id":
        flagged, rest = True, rest[:-1]
    if not flagged:
        return False, None
    return True, (prefix + sep.join(rest)) if _meaningful(sep.join(rest), sep) else None


def _meaningful(body: str, sep: str) -> bool:
    """False when nothing but separators and the CRM `c` suffix is left."""
    b = body.strip(sep)
    if b.lower() == "c" and body.startswith(sep):
        return False
    return bool(b)


_REAL_WORD_LEN = 8  # a splittable segment this long, or seen standalone twice, is a real word
_MIN_PART = 4  # split parts that are not configured vocabulary or redundant words need this many letters


def _split(seg: str, vocab: set[str], short: set[str], fixed: frozenset[str] = frozenset()) -> list[str] | None:
    """Fewest-words split of `seg` into >= 2 known words (DP word-break), or None.

    The single piece covering the whole word is refused. Parts must be configured vocabulary or
    redundant words, or catalog words of at least `_MIN_PART` letters.
    """
    best: list[list[str] | None] = [None] * (len(seg) + 1)
    best[0] = []
    for i in range(1, len(seg) + 1):
        for j in range(i):
            prev = best[j]
            if prev is None or (j == 0 and i == len(seg)):
                continue
            w = seg[j:i]
            if not (w in fixed or w in short or (len(w) >= _MIN_PART and w in vocab)):
                continue
            cur = best[i]
            if cur is None or len(prev) + 1 < len(cur):
                best[i] = [*prev, w]
    res = best[len(seg)]
    return res if res is not None and len(res) >= 2 else None


class _Vocab:
    """Words of the catalog: standalone segments that cannot themselves be split into other words.

    Words from `conventions.vocabulary` are always kept as words, never split.
    """

    def __init__(self, snap: Snapshot, conv: ConventionsConfig) -> None:
        sep = conv.word_separator
        names = [t.name for t in snap.tables] + [c.name for t in snap.tables for c in t.columns]
        self.seen: dict[str, set[str]] = {}
        for n in names:
            for s in n.split(sep):
                if len(s) >= _MIN_WORD and _ALPHA.match(s):
                    self.seen.setdefault(s, set()).add(n)
        cands = set(self.seen)
        self.fixed = frozenset(w.lower() for w in conv.vocabulary if len(w) >= _MIN_WORD and _ALPHA.match(w.lower()))
        cands |= self.fixed
        self.short = {w.lower() for ws in conv.redundant_words.values() for w in ws if len(w) >= 2 and _ALPHA.match(w.lower())}
        # a splittable segment stays a word when seen standalone in >= 2 names or when it is >= 8 letters long
        self.words = {
            w
            for w in cands
            if w in self.fixed
            or len(self.seen.get(w, ())) >= 2
            or len(w) >= _REAL_WORD_LEN
            or _split(w, cands, self.short, self.fixed) is None
        }

    def split(self, seg: str, name: str = "") -> list[str] | None:
        """Split `seg` of column/table `name`; the name itself is no evidence that `seg` is a real word."""
        if not _ALPHA.match(seg):
            return None
        if seg in self.words:
            others = self.seen.get(seg, set()) - {name}
            if seg in self.fixed or others or _split(seg, self.words - {seg}, self.short, self.fixed) is None:
                return None
        return _split(seg, self.words - {seg}, self.short, self.fixed)


# ---------------------------------------------------------------- grouping


def _source_of(table: Table, snap: Snapshot, profile: Profile) -> str:
    fqn, bare = table.fqn.lower(), table.name.lower()
    wanted = {s.name: {c.lower() for c in s.connections} for s in profile.sources}
    etl: EtlProject | None = snap.etl
    if etl is not None:
        for unit in etl.units:
            writes_it = any(w.table.lower() == fqn or ("." not in w.table and w.table.lower() == bare) for w in unit.writes)
            if not writes_it:
                continue
            conns = {
                s.option("connection").lower() for s in unit.steps if s.type == "TableInput" and s.option("connection")
            }
            for src_name, names in wanted.items():
                if conns & names:
                    return src_name
    for src in profile.sources:
        if any(fnmatchcase(fqn, pattern.lower()) for pattern in src.tables):
            return src.name
    return UNKNOWN_SOURCE


def _groups(snap: Snapshot, profile: Profile) -> dict[tuple[str, str], list[Table]]:
    ignored = {s.lower() for s in profile.ignore_schemas}
    groups: dict[tuple[str, str], list[Table]] = defaultdict(list)
    for table in snap.tables:
        if table.schema.lower() in ignored:
            continue
        layer = layer_of(table.schema, table.name, profile.layers)
        layer_name = layer.name if layer is not None else NO_LAYER
        source = _source_of(table, snap, profile) if layer_name == RAW_LAYER else ""
        groups[(layer_name, source)].append(table)
    return groups


# ---------------------------------------------------------------- aspects


def _bucket(buckets: dict[str, list[str]], label: str, example: str) -> None:
    buckets.setdefault(label, []).append(example)


def _is_view(table: Table) -> bool:
    return table.kind != "table"


def _columns(tables: list[Table]) -> list[tuple[Table, Column]]:
    return [(t, c) for t in tables for c in t.columns]


def _name_style_columns(tables: list[Table], conv: ConventionsConfig) -> _Outcome:
    out = _Outcome({})
    for _t, c in _columns(tables):
        _bucket(out.buckets, name_style(c.name), c.name)
    return out


def _name_style_tables(tables: list[Table], conv: ConventionsConfig) -> _Outcome:
    out = _Outcome({})
    for t in tables:
        _bucket(out.buckets, name_style(t.name), t.name)
    return out


def _view_suggestion(name: str, conv: ConventionsConfig) -> str:
    head, _, rest = name.partition(conv.word_separator)
    if rest and head.lower() in {"v", "vw", "view"}:
        return conv.view_prefix + rest
    return conv.view_prefix + name


def _view_prefix(tables: list[Table], conv: ConventionsConfig) -> _Outcome:
    views = [t for t in tables if _is_view(t)]
    out = _Outcome({}, deviations=[])
    vp = conv.view_prefix
    for v in views:
        if vp and v.name.startswith(vp):
            _bucket(out.buckets, vp, v.name)
            out.ok += 1
        else:
            _bucket(out.buckets, _first_segment_prefix(v.name, conv.word_separator), v.name)
            if vp:
                reason = f"view name does not start with {vp}"
                out.deviations.append(Deviation(v.fqn, v.name, _view_suggestion(v.name, conv), reason))
    out.total = len(views)
    # keep the chosen prefix plus the five most common others
    others = sorted((k for k in out.buckets if k != vp), key=lambda k: (-len(out.buckets[k]), k))
    for k in others[_TOP:]:
        del out.buckets[k]
    return out


def _clean_body(prefix: str, body: str, conv: ConventionsConfig, vocab: _Vocab) -> str | None:
    """Drop the words that repeat the prefix meaning; None when nothing meaningful is left."""
    sep = conv.word_separator
    words = {w.lower() for w in conv.redundant_words.get(prefix, [])}
    kept: list[str] = []
    for seg in body.split(sep):
        low = seg.lower()
        if low in words:
            continue
        parts = vocab.split(low) if low == seg else None
        if parts:
            kept.extend(p for p in parts if p not in words)
            continue
        for w in sorted(words, key=lambda x: (-len(x), x)):
            if len(w) < _MIN_WORD:
                continue
            if low.startswith(w) and low[len(w) :] in vocab.words:
                seg = seg[len(w) :]
                break
            if low.endswith(w) and low[: -len(w)] in vocab.words:
                seg = seg[: -len(w)]
                break
        kept.append(seg)
    cleaned = sep.join(kept)
    return cleaned if _meaningful(cleaned, sep) else None


def _type_suggestion(name: str, concept: Concept, conv: ConventionsConfig, vocab: _Vocab) -> str | None:
    body = _clean_body(concept.prefix, name, conv, vocab)
    return concept.prefix + body if body else None


def _concept_prefix(tables: list[Table], conv: ConventionsConfig, vocab: _Vocab) -> _Outcome:
    out = _Outcome({}, deviations=[])
    for cname in sorted(conv.concepts):
        concept = conv.concepts[cname]
        others = [c for n, c in conv.concepts.items() if n != cname]
        foreign = tuple({p for c in others for p in (c.prefix, *c.alternatives) if p})
        alts = sorted(concept.alternatives, key=lambda a: (-len(a), a))
        for t, c in _columns(tables):
            # literal startswith: "_" is not a wildcard here (it is in SQL LIKE)
            if concept.prefix and c.name.startswith(concept.prefix):
                _bucket(out.buckets, f"{cname}:{concept.prefix}", c.name)
                out.ok += 1
                out.total += 1
                continue
            alt = next((a for a in alts if c.name.startswith(a)), None)
            if alt is None:
                family = type_family(c.udt_name, c.data_type) or c.udt_name
                if (
                    concept.detect_by_type
                    and concept.prefix
                    and family in concept.types
                    and not c.name.startswith(foreign)
                ):
                    _bucket(out.buckets, f"{cname}:by_type", c.name)
                    out.total += 1
                    suggestion = _type_suggestion(c.name, concept, conv, vocab)
                    reason = f"{family} column without {concept.prefix}"
                    if suggestion is None:
                        reason += "; rename by hand"
                    out.deviations.append(Deviation(t.fqn, c.name, suggestion, reason))
                continue
            _bucket(out.buckets, f"{cname}:{alt}", c.name)
            if not concept.prefix:
                continue
            out.total += 1
            rest = c.name[len(alt) :]
            suggestion = None
            body = c.name[len(alt) : max(len(alt), len(c.name) - 3)] if c.name.endswith("__c") else rest
            if _meaningful(body, conv.word_separator):
                suggestion = concept.prefix + rest
                words = conv.redundant_words.get(concept.prefix)
                if words:
                    _, cleaned = _redundancy(suggestion, concept.prefix, words, conv.word_separator)
                    suggestion = cleaned or suggestion
                    again = _clean_body(concept.prefix, suggestion[len(concept.prefix) :], conv, vocab)
                    suggestion = concept.prefix + again if again else suggestion
            reason = f"concept '{cname}' uses {alt} instead of {concept.prefix}"
            if suggestion is None:
                reason += "; rename by hand"
            out.deviations.append(Deviation(t.fqn, c.name, suggestion, reason))
    return out


def _prefix_type(tables: list[Table], conv: ConventionsConfig) -> _Outcome:
    out = _Outcome({}, deviations=[])
    for cname in sorted(conv.concepts):
        concept = conv.concepts[cname]
        if not concept.prefix or not concept.types:
            continue
        for t, c in _columns(tables):
            if not c.name.startswith(concept.prefix):
                continue
            family = type_family(c.udt_name, c.data_type) or c.udt_name
            _bucket(out.buckets, f"{concept.prefix}:{family}", c.name)
            out.total += 1
            if family in concept.types:
                out.ok += 1
            else:
                reason = f"{concept.prefix} expects {'/'.join(concept.types)}, found {family}"
                out.deviations.append(Deviation(t.fqn, f"{c.name} ({family})", None, reason))
    return out


def _view_keys(conv: ConventionsConfig) -> set[str]:
    return {"vw" + conv.word_separator, conv.view_prefix} - {""}


def _redundancy_aspect(tables: list[Table], conv: ConventionsConfig) -> _Outcome:
    sep = conv.word_separator
    view_keys = _view_keys(conv)
    col_keys = [k for k in conv.redundant_words if k not in view_keys]
    vw_keys = [k for k in conv.redundant_words if k in view_keys]
    out = _Outcome({}, deviations=[])

    def check(obj: str, name: str, keys: list[str]) -> None:
        prefix = _longest_prefix(name, keys)
        if prefix is None:
            return
        out.total += 1
        redundant, suggestion = _redundancy(name, prefix, conv.redundant_words[prefix], sep)
        if redundant:
            _bucket(out.buckets, "redundant", name)
            reason = f"{prefix} already says what the next word repeats"
            if suggestion is None:
                reason += "; rename by hand"
            out.deviations.append(Deviation(obj, name, suggestion, reason))
        else:
            _bucket(out.buckets, "clean", name)
            out.ok += 1

    for t in tables:
        if _is_view(t):
            check(t.fqn, t.name, vw_keys)
        for c in t.columns:
            check(t.fqn, c.name, col_keys)
    return out


def _word_separation(tables: list[Table], conv: ConventionsConfig, vocab: _Vocab) -> _Outcome:
    sep = conv.word_separator
    view_keys = _view_keys(conv)
    col_prefixes = sorted({c.prefix for c in conv.concepts.values() if c.prefix} | set(conv.redundant_words))
    col_prefixes = [p for p in col_prefixes if p not in view_keys]
    out = _Outcome({}, deviations=[])

    def check(obj: str, name: str, prefixes: list[str]) -> None:
        prefix = _longest_prefix(name, prefixes)
        if prefix is None:
            return
        out.total += 1
        segs = name[len(prefix) :].split(sep)
        splits = [vocab.split(seg, name) for seg in segs]
        if any(splits):
            fixed = sep.join(sep.join(sp) if sp else seg for seg, sp in zip(segs, splits, strict=True))
            bad = next(seg for seg, sp in zip(segs, splits, strict=True) if sp)
            _bucket(out.buckets, "concatenated", name)
            reason = f"'{bad}' after {prefix} joins several words without '{sep}'"
            cleaned = _clean_body(prefix, fixed, conv, vocab)
            if cleaned is None:
                reason += "; rename by hand"
            out.deviations.append(Deviation(obj, name, prefix + cleaned if cleaned else None, reason))
        else:
            _bucket(out.buckets, "separated", name)
            out.ok += 1

    for t in tables:
        if _is_view(t) and conv.view_prefix:
            check(t.fqn, t.name, [conv.view_prefix])
        for c in t.columns:
            check(t.fqn, c.name, col_prefixes)
    return out


def _table_names(tables: list[Table], conv: ConventionsConfig) -> _Outcome:
    out = _Outcome({})
    prefixes: dict[str, list[str]] = {}
    for t in tables:
        if _is_view(t):
            continue
        if t.name.endswith("__c"):
            label = "crm_suffix"
        elif _CODE_STYLE.match(t.name):
            label = "code_style"
        else:
            label = "plural" if is_plural(to_snake(t.name).split("_")[-1]) else "singular"
        _bucket(out.buckets, label, t.name)
        _bucket(prefixes, "prefix:" + _first_segment_prefix(t.name, conv.word_separator), t.name)
    for label in sorted(prefixes, key=lambda k: (-len(prefixes[k]), k))[:_TOP]:
        out.buckets[label] = prefixes[label]
    return out


def _etl_names(etl: EtlProject, profile: Profile) -> _Outcome:
    sep = profile.conventions.word_separator
    out = _Outcome({})
    for path in [u.path for u in etl.units] + [j.path for j in etl.jobs]:
        stem = (PureWindowsPath(path) if "\\" in path else PurePosixPath(path)).stem
        _bucket(out.buckets, "file_prefix:" + stem.split(sep, 1)[0], stem)
    for unit in etl.units:
        for step in unit.steps:
            _bucket(out.buckets, "step:generic" if is_generic_step(unit, step, profile) else "step:descriptive", step.name)
    for conn in [c for u in etl.units for c in u.connections] + [c for j in etl.jobs for c in j.connections]:
        _bucket(out.buckets, "connection:" + conn.name, conn.name)
    return out


# ---------------------------------------------------------------- assembly


def _variants(buckets: dict[str, list[str]]) -> tuple[Variant, ...]:
    ordered = sorted(buckets.items(), key=lambda kv: (-len(kv[1]), kv[0]))
    return tuple(Variant(label, len(items), tuple(sorted(set(items))[:_MAX_EXAMPLES])) for label, items in ordered if items)


def _adherence(out: _Outcome) -> Adherence | None:
    if out.total == 0 or out.deviations is None:
        return None
    devs = sorted(out.deviations, key=lambda d: (d.object, d.current, d.suggestion or "", d.reason))
    return Adherence(out.ok, out.total, round(100.0 * out.ok / out.total, 1), tuple(devs))


def _configured(aspect: str, conv: ConventionsConfig) -> bool:
    prefixed = [c for c in conv.concepts.values() if c.prefix]
    return {
        "view_prefix": bool(conv.view_prefix),
        "concept_prefix": bool(prefixed),
        "prefix_type": any(c.types for c in prefixed),
        "redundancy": bool(conv.redundant_words),
        "word_separation": bool(prefixed or conv.redundant_words or conv.view_prefix),
    }.get(aspect, False)


_TABLE_ASPECTS: dict[str, Any] = {
    "name_style_columns": _name_style_columns,
    "name_style_tables": _name_style_tables,
    "view_prefix": _view_prefix,
    "concept_prefix": _concept_prefix,
    "prefix_type": _prefix_type,
    "redundancy": _redundancy_aspect,
    "word_separation": _word_separation,
    "table_names": _table_names,
}


_MAX_IDENT = 63  # PostgreSQL identifier limit
_SAFE_ASPECTS = ("concept_prefix", "redundancy", "word_separation")


def _drop(d: Deviation, why: str) -> Deviation:
    return replace(d, suggestion=None, reason=f"{d.reason}; rename by hand: {why}" if "rename by hand" not in d.reason else f"{d.reason}: {why}")


def _safe_suggestions(out: _Outcome, tables: list[Table]) -> None:
    """Drop suggestions that cannot be applied: too long, existing column, or suggested twice in one table."""
    if not out.deviations:
        return
    columns = {t.fqn: {c.name for c in t.columns} for t in tables}
    devs = [
        _drop(d, f"{d.suggestion} exceeds {_MAX_IDENT} characters") if d.suggestion and len(d.suggestion) > _MAX_IDENT else d
        for d in out.deviations
    ]
    count: dict[tuple[str, str], int] = defaultdict(int)
    for d in devs:
        if d.suggestion:
            count[(d.object, d.suggestion)] += 1
    out.deviations = [
        _drop(d, f"{d.suggestion} already exists")
        if d.suggestion and d.suggestion in columns.get(d.object, ()) and d.current in columns.get(d.object, ())
        else _drop(d, f"{d.suggestion} would be suggested for several columns")
        if d.suggestion and count[(d.object, d.suggestion)] > 1
        else d
        for d in devs
    ]


def build_catalog(snap: Snapshot, profile: Profile) -> Catalog:
    conv = profile.conventions
    groups = _groups(snap, profile)
    vocab = _Vocab(snap, conv)
    results: list[AspectResult] = []
    for (layer, source), tables in groups.items():
        applies = layer in conv.applies_to_layers
        for aspect, fn in _TABLE_ASPECTS.items():
            if aspect == "word_separation" and not applies:
                continue  # only meaningful where the standard is enforced
            out = fn(tables, conv, vocab) if aspect in ("concept_prefix", "word_separation") else fn(tables, conv)
            variants = _variants(out.buckets)
            if not variants:
                continue
            if aspect in _SAFE_ASPECTS:
                _safe_suggestions(out, tables)
            adherence = _adherence(out) if applies and _configured(aspect, conv) else None
            results.append(AspectResult(aspect, layer, source, variants, adherence))
    if snap.etl is not None:
        variants = _variants(_etl_names(snap.etl, profile).buckets)
        if variants:
            results.append(AspectResult("etl_names", ETL_LAYER, "", variants, None))
    order = {a: i for i, a in enumerate(ASPECTS)}
    results.sort(key=lambda r: (order[r.aspect], r.layer, r.source))
    raw_sources = sorted({s for (layer, s) in groups if layer == RAW_LAYER})
    unknown = sum(len(t) for (layer, s), t in groups.items() if layer == RAW_LAYER and s == UNKNOWN_SOURCE)
    return Catalog(tuple(results), tuple(raw_sources), unknown)
