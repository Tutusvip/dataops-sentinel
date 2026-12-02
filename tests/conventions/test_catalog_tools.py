"""catalog_conventions MCP tool (both modes), `sentinel catalog` CLI and the formatting helpers."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from factories import col, make_profile, snap, table, view
from mcp.client import Client
from test_conventions_catalog import full_snapshot, profile
from typer.testing import CliRunner

import sentinel.cli as cli
from sentinel.conventions import build_catalog
from sentinel.conventions.format import catalog_markdown, format_catalog_detail, format_catalog_summary
from sentinel.errors import SentinelError
from sentinel.mcp_server import build_server
from sentinel.models import Snapshot
from sentinel.store import Store

runner = CliRunner()


def text(result) -> str:
    return result.content[0].text


def _server(analysis_only: bool):
    async def provide(schemas, categories=None):
        return full_snapshot()

    return build_server(profile(), Store(":memory:"), provide, analysis_only=analysis_only)


@pytest.mark.parametrize("analysis_only", [False, True])
async def test_tool_in_both_modes(analysis_only: bool) -> None:
    async with Client(_server(analysis_only)) as client:
        tools = (await client.list_tools()).tools
        tool = next(t for t in tools if t.name == "catalog_conventions")
        assert len(tool.description.split()) <= 25
        result = await client.call_tool("catalog_conventions", {})
        assert result.is_error and "run_audit" in text(result)  # no run yet
        await client.call_tool("run_audit", {})
        summary = text(await client.call_tool("catalog_conventions", {}))
        assert summary.startswith("conventions catalog;") and "view_prefix|trusted|" in summary
        assert "adherence 50% (2/4)" in summary
        detail = text(await client.call_tool("catalog_conventions", {"aspect": "view_prefix", "layer": "trusted"}))
        assert "v_estoque|vw_estoque" in detail and "vw_: 2 e.g." in detail
        for bad, expect in [
            ({"aspect": "nope"}, "name_style_columns"),
            ({"layer": "nope"}, "trusted"),
            ({"source": "nope"}, "erp"),
        ]:
            err = await client.call_tool("catalog_conventions", bad)
            assert err.is_error and expect in text(err) and "unknown" in text(err)


def test_summary_and_detail_paging() -> None:
    cat = build_catalog(full_snapshot(), profile())
    summary = format_catalog_summary(cat)
    assert summary.isascii() and "raw sources: crm, erp, unknown" in summary
    assert "1 raw tables have no source" in summary
    one = format_catalog_detail(cat, "redundancy", "trusted", max_tokens=500)
    assert "dt_data_entrega|dt_entrega" in one
    assert format_catalog_detail(cat, "redundancy", "trusted", "", None, 500) == one
    # tiny budget: the first page is truncated and the cursor leads to rows that were not on it
    small = format_catalog_detail(cat, "redundancy", "trusted", max_tokens=1)
    assert "next_cursor: " in small
    cursor = small.split("next_cursor: ")[1].split()[0]
    nxt = format_catalog_detail(cat, "redundancy", "trusted", cursor=cursor, max_tokens=1)
    assert nxt != small and "showing from #2" in nxt
    with pytest.raises(SentinelError):
        format_catalog_detail(cat, cursor="garbage")


def test_markdown_has_sections_deviations_and_choice_lines() -> None:
    cat = build_catalog(full_snapshot(), profile())
    md = catalog_markdown(cat, "db")
    assert md.startswith("# Conventions catalog - db")
    assert "## view_prefix" in md and "## etl_names" in md
    assert "| trusted.v_estoque | v_estoque | vw_estoque |" in md
    assert "Escolha: [ ]" in md  # raw/etl/no-standard groups
    assert md.count("| variant | count | examples |") == len(cat.results)


def _config(tmp_path: Path, extra: str = "") -> Path:
    cfg = tmp_path / "sentinel.yaml"
    cfg.write_text(
        f"report_dir: '{(tmp_path / 'reports').as_posix()}'\nstore_path: '{(tmp_path / 's.db').as_posix()}'\n" + extra,
        encoding="utf-8",
    )
    return cfg


CONV_YAML = """layers:
  - {name: trusted, schema: trusted}
conventions:
  applies_to_layers: [trusted]
  view_prefix: vw_
"""


@pytest.fixture
def fake_db(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_snapshot(dsn, profile, schemas, categories=None):
        return snap(view("trusted.v_x", col("a")), table("trusted.t", col("Nomeç"), pk=()))

    monkeypatch.setattr(cli, "snapshot_from_dsn", fake_snapshot)
    monkeypatch.setenv("SENTINEL_DSN", "postgresql://x@y/z")


def test_cli_catalog_md_and_json(tmp_path: Path, fake_db: None) -> None:
    cfg = _config(tmp_path, CONV_YAML)
    result = runner.invoke(cli.app, ["catalog", "-c", str(cfg)])
    assert result.exit_code == 0, result.output
    files = list((tmp_path / "reports").glob("catalog-*.md"))
    assert len(files) == 1
    body = files[0].read_text(encoding="utf-8")
    assert body.isascii() and "| trusted.v_x | v_x | vw_x |" in body
    assert "catalog: " in result.output and "conventions catalog;" in result.output

    result = runner.invoke(cli.app, ["catalog", "-c", str(cfg), "--format", "json"])
    assert result.exit_code == 0, result.output
    js = next((tmp_path / "reports").glob("catalog-*.json"))
    assert "results" in json.loads(js.read_text(encoding="utf-8"))


def test_cli_catalog_errors(tmp_path: Path, fake_db: None, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = _config(tmp_path)
    bad = runner.invoke(cli.app, ["catalog", "-c", str(cfg), "--format", "html"])
    assert bad.exit_code == 2 and "md or json" in bad.output
    monkeypatch.delenv("SENTINEL_DSN", raising=False)
    nodsn = runner.invoke(cli.app, ["catalog", "-c", str(cfg)])
    assert nodsn.exit_code == 2 and "SENTINEL_DSN" in nodsn.output


def test_get_profile_shows_conventions_compactly() -> None:
    from sentinel.formatting import format_profile

    line = next(ln for ln in format_profile(profile()).splitlines() if ln.startswith("conventions:"))
    assert "views vw_" in line and "data=dt_" in line and "sources erp,crm" in line
    assert not any(ln.startswith("conventions:") for ln in format_profile(make_profile()).splitlines())


def test_cursor_is_bound_to_its_filters() -> None:
    cat = build_catalog(full_snapshot(), profile())
    small = format_catalog_detail(cat, "redundancy", "trusted", max_tokens=1)
    cursor = small.split("next_cursor: ")[1].split()[0]
    with pytest.raises(SentinelError, match="cursor belongs to another filter; start without cursor"):
        format_catalog_detail(cat, "concept_prefix", "trusted", cursor=cursor, max_tokens=1)


def test_summary_caps_sources_and_lists_adherence_first() -> None:
    from sentinel.conventions.catalog import Adherence, AspectResult, Catalog, Variant

    v = (Variant("x", 1, ("x",)),)
    plain = [AspectResult("name_style_columns", f"l{i}", "", v, None) for i in range(40)]
    adh = AspectResult("view_prefix", "z", "", v, Adherence(1, 2, 50.0, ()))
    cat = Catalog((*plain, adh), tuple(f"s{i:02d}" for i in range(15)))
    out = format_catalog_summary(cat)
    assert "+10 more" in out and "s14" not in out
    assert out.splitlines()[1].startswith("view_prefix|z|")


async def test_catalog_note_without_etl_and_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    import sentinel.mcp_server as ms

    calls: list[int] = []
    real = ms.build_catalog
    monkeypatch.setattr(ms, "build_catalog", lambda s, p: calls.append(1) or real(s, p))
    no_etl = Snapshot(**{**full_snapshot().__dict__, "etl": None})

    async def provide(schemas, categories=None):
        return no_etl

    async with Client(build_server(profile(), Store(":memory:"), provide)) as client:
        await client.call_tool("run_audit", {})
        out = text(await client.call_tool("catalog_conventions", {}))
        assert "ETL not in this snapshot; raw sources from names only" in out
        await client.call_tool("catalog_conventions", {"aspect": "redundancy"})
        assert len(calls) == 1
