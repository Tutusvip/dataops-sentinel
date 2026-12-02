"""ASCII renderings of the conventions catalog: compact summary and detail (MCP/CLI), full markdown (disk)."""

from __future__ import annotations

import hashlib

from sentinel.budget import decode_cursor, encode_cursor, fit_rows
from sentinel.conventions.catalog import ASPECTS, AspectResult, Catalog
from sentinel.errors import SentinelError

SUMMARY_MAX_LINES = 24
DETAIL_HEADER = ("layer", "object", "current", "suggestion", "reason")
_DETAIL_VARIANTS = 5
_DETAIL_RESULTS = 6
_MAX_SOURCES = 5
_DRILL = "next: catalog_conventions(aspect=..., layer=..., source=...) lists variants, examples and deviations with suggestions"


def _where(r: AspectResult) -> str:
    return r.layer + (f"/{r.source}" if r.source else "")


def _dominant(r: AspectResult) -> str:
    total = sum(v.count for v in r.variants) or 1
    top = r.variants[0]
    return f"{top.label} {round(100 * top.count / total)}% ({len(r.variants)} variants)"


def _adherence_text(r: AspectResult) -> str:
    a = r.adherence
    return f"; adherence {a.pct:.0f}% ({a.ok}/{a.total})" if a is not None else ""


def _sources_text(sources: tuple[str, ...]) -> str:
    if not sources:
        return "-"
    shown = ", ".join(sources[:_MAX_SOURCES])
    return shown + (f" +{len(sources) - _MAX_SOURCES} more" if len(sources) > _MAX_SOURCES else "")


def format_catalog_summary(catalog: Catalog) -> str:
    if not catalog.results:
        return "conventions catalog: nothing to describe (no tables in the audited layers)"
    lines = [
        f"conventions catalog; {len(catalog.results)} aspect/layer groups; raw sources: {_sources_text(catalog.sources)}"
    ]
    ordered = [r for r in catalog.results if r.adherence is not None] + [r for r in catalog.results if r.adherence is None]
    shown = ordered[:SUMMARY_MAX_LINES]
    lines += [f"{r.aspect}|{_where(r)}|{_dominant(r)}{_adherence_text(r)}" for r in shown]
    if len(catalog.results) > len(shown):
        lines.append(f"... and {len(catalog.results) - len(shown)} more groups; filter with aspect= or layer=")
    if catalog.unknown_source_tables:
        lines.append(f"{catalog.unknown_source_tables} raw tables have no source; map them in sources: of sentinel.yaml")
    lines.append(_DRILL)
    return "\n".join(lines)


def _check_filters(catalog: Catalog, aspect: str, layer: str, source: str) -> None:
    layers = sorted({r.layer for r in catalog.results})
    if aspect and aspect not in ASPECTS:
        raise SentinelError(f"unknown aspect '{aspect}'; use one of: {', '.join(ASPECTS)}")
    if layer and layer not in layers:
        raise SentinelError(f"unknown layer '{layer}'; use one of: {', '.join(layers) or '-'}")
    if source and source not in catalog.sources:
        raise SentinelError(f"unknown source '{source}'; use one of: {', '.join(catalog.sources) or '-'}")


def _variant_lines(r: AspectResult, limit: int) -> list[str]:
    lines = [f"{r.aspect} {_where(r)}{_adherence_text(r)}"]
    for v in r.variants[:limit]:
        lines.append(f"  {v.label}: {v.count} e.g. {', '.join(v.examples)}")
    if len(r.variants) > limit:
        lines.append(f"  ... and {len(r.variants) - limit} more variants")
    return lines


def format_catalog_detail(
    catalog: Catalog,
    aspect: str = "",
    layer: str = "",
    source: str = "",
    cursor: str | None = None,
    max_tokens: int = 1000,
    page_size: int = 20,
) -> str:
    _check_filters(catalog, aspect, layer, source)
    matches = [
        r
        for r in catalog.results
        if (not aspect or r.aspect == aspect) and (not layer or r.layer == layer) and (not source or r.source == source)
    ]
    if not matches:
        return "no catalog data for these filters"
    preamble: list[str] = []
    for r in matches[:_DETAIL_RESULTS]:
        preamble += _variant_lines(r, _DETAIL_VARIANTS)
    if len(matches) > _DETAIL_RESULTS:
        preamble.append(f"... and {len(matches) - _DETAIL_RESULTS} more groups; narrow with aspect=, layer= or source=")
    rows = [
        [_where(r), d.object, d.current, d.suggestion or "-", d.reason]
        for r in matches
        if r.adherence is not None
        for d in r.adherence.deviations
    ]
    tag = hashlib.sha1(f"{aspect}|{layer}|{source}".encode()).hexdigest()[:6]
    if cursor:
        if not cursor.startswith(tag + "-"):
            raise SentinelError("cursor belongs to another filter; start without cursor")
        cursor = cursor[len(tag) + 1 :]
    offset = decode_cursor(cursor)
    if not rows:
        return "\n".join([*preamble, "no deviations (no standard configured or all names conform)"])
    if offset >= len(rows):
        return f"no deviations at offset {offset} (total {len(rows)})"
    head = "\n".join([*preamble, f"{len(rows)} deviations; showing from #{offset + 1}"])
    # fit_rows counts offsets from the page start: page over the remaining rows and re-base next_cursor
    page = fit_rows(head, DETAIL_HEADER, rows[offset : offset + page_size], max_tokens=max_tokens, total=len(rows) - offset, offset=0)
    return "\n".join(
        f"next_cursor: {tag}-{encode_cursor(offset + page.shown)}" if ln.startswith("next_cursor: ") else ln
        for ln in page.text.splitlines()
    )


def _md(text: object) -> str:
    return str(text).replace("|", "\\|").replace("\n", " ")


def catalog_markdown(catalog: Catalog, database: str = "") -> str:
    """Full report, no caps: variants, every deviation, and a choice line where no standard is configured."""
    out = [f"# Conventions catalog{f' - {database}' if database else ''}", ""]
    out.append(f"Raw sources: {', '.join(catalog.sources) or '-'}; raw tables without source: {catalog.unknown_source_tables}")
    for aspect in ASPECTS:
        results = [r for r in catalog.results if r.aspect == aspect]
        if not results:
            continue
        out += ["", f"## {aspect}"]
        for r in results:
            out += ["", f"### {_where(r)}{_adherence_text(r)}", "", "| variant | count | examples |", "|---|---|---|"]
            out += [f"| {_md(v.label)} | {v.count} | {_md(', '.join(v.examples))} |" for v in r.variants]
            if r.adherence is not None and r.adherence.deviations:
                out += ["", "| object | current | suggestion | reason |", "|---|---|---|---|"]
                out += [
                    f"| {_md(d.object)} | {_md(d.current)} | {_md(d.suggestion or '-')} | {_md(d.reason)} |"
                    for d in r.adherence.deviations
                ]
            if r.adherence is None:
                out += ["", "Escolha: [ ]"]  # no configured standard here: the human picks one
    return "\n".join(out) + "\n"
