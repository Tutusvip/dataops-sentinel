"""The low-consumption promise of the spec (section 7.4), enforced as tests."""

import json
from pathlib import Path

from factories import col, make_profile, snap, table
from mcp.client import Client

from sentinel.budget import estimate_tokens
from sentinel.mcp_server import INSTRUCTIONS, build_server
from sentinel.models import Snapshot
from sentinel.store import Store


def huge_snapshot(n: int = 1500) -> Snapshot:
    """~14 findings per table -> ~20k findings."""
    return snap(
        *(
            table(
                f"public.TbLegacyTable{i:04d}",
                col("ID", "int4"),
                col("Payload", "json"),
                col("CreatedOn", "timestamp"),
                col("Flag", "bool"),
                col("customer_id", "int8"),
                pk=(),
                comment=None,
            )
            for i in range(n)
        )
    )


def _server(tmp_path: Path, snapshot: Snapshot):
    async def provide(schemas, categories=None):
        return snapshot

    profile = make_profile({"report_dir": (tmp_path / "reports").as_posix()})
    return build_server(profile, Store(":memory:"), provide)


def text(result) -> str:
    return result.content[0].text


async def test_fixed_cost_of_tool_definitions(tmp_path: Path) -> None:
    async with Client(_server(tmp_path, snap())) as client:
        tools = (await client.list_tools()).tools
    cost = estimate_tokens(INSTRUCTIONS) + sum(
        estimate_tokens(json.dumps(t.model_dump(mode="json", exclude_none=True), separators=(",", ":"))) for t in tools
    )
    assert cost <= 2500, cost


async def test_fixed_cost_in_analysis_only_mode(tmp_path: Path) -> None:
    from sentinel.mcp_server import INSTRUCTIONS_ANALYSIS_ONLY

    async def provide(schemas, categories=None):
        return snap()

    profile = make_profile({"report_dir": (tmp_path / "reports").as_posix()})
    server = build_server(profile, Store(":memory:"), provide, analysis_only=True)
    async with Client(server) as client:
        tools = (await client.list_tools()).tools
    assert len(tools) == 8
    cost = estimate_tokens(INSTRUCTIONS_ANALYSIS_ONLY) + sum(
        estimate_tokens(json.dumps(t.model_dump(mode="json", exclude_none=True), separators=(",", ":"))) for t in tools
    )
    assert cost <= 2500, cost


async def test_responses_stay_within_budget_on_a_huge_database(tmp_path: Path) -> None:
    async with Client(_server(tmp_path, huge_snapshot())) as client:
        audit = text(await client.call_tool("run_audit", {}))
        assert estimate_tokens(audit) <= 600, estimate_tokens(audit)

        page = text(await client.call_tool("list_findings", {}))
        assert estimate_tokens(page) <= 1200, estimate_tokens(page)
        assert "next_cursor:" in page

        big = text(await client.call_tool("list_findings", {"limit": 100}))
        assert estimate_tokens(big) <= 4000, estimate_tokens(big)

        first_id = int(page.splitlines()[2].split("|")[0])
        explain = text(await client.call_tool("explain_finding", {"finding_id": first_id}))
        assert estimate_tokens(explain) <= 800, estimate_tokens(explain)

        described = text(await client.call_tool("describe_object", {"name": "public.TbLegacyTable0000"}))
        assert estimate_tokens(described) <= 4000

        report = text(await client.call_tool("export_report", {}))
        assert estimate_tokens(report) <= 100

        await client.call_tool("run_audit", {})
        compared = text(await client.call_tool("compare_runs", {}))
        assert estimate_tokens(compared) <= 800, estimate_tokens(compared)


async def test_compare_runs_with_many_new_and_resolved_findings_stays_small(tmp_path: Path) -> None:
    big, half = huge_snapshot(), huge_snapshot(750)
    current = [half]

    async def provide(schemas, categories=None):
        return current[0]

    profile = make_profile({"report_dir": (tmp_path / "reports").as_posix()})
    async with Client(build_server(profile, Store(":memory:"), provide)) as client:
        await client.call_tool("run_audit", {})
        current[0] = big
        await client.call_tool("run_audit", {})
        grew = text(await client.call_tool("compare_runs", {}))
        current[0] = half
        await client.call_tool("run_audit", {})
        shrank = text(await client.call_tool("compare_runs", {}))
    for out in (grew, shrank):
        assert estimate_tokens(out) <= 800, estimate_tokens(out)
    print("compare_runs tokens", estimate_tokens(grew), estimate_tokens(shrank))


async def test_check_query_response_is_small(tmp_path: Path) -> None:
    sql = "; ".join(["SELECT * FROM app.a a, app.b b WHERE a.id NOT IN (SELECT x FROM app.c) OFFSET 99999"] * 50)
    async with Client(_server(tmp_path, snap())) as client:
        out = text(await client.call_tool("check_query", {"sql": sql}))
    assert estimate_tokens(out) <= 400, estimate_tokens(out)


async def test_describe_etl_object_stays_within_budget(tmp_path: Path) -> None:
    from etl_fixtures import LAYERED, PENTAHO

    from sentinel.etl import attach_etl

    profile = make_profile({**LAYERED, "report_dir": (tmp_path / "reports").as_posix()})
    snapshot = attach_etl(snap(), profile, PENTAHO)

    async def provide(schemas, categories=None):
        return snapshot

    async with Client(build_server(profile, Store(":memory:"), provide)) as client:
        await client.call_tool("run_audit", {})
        out = text(await client.call_tool("describe_object", {"name": "etl:TRUSTED/HANA_TRUSTED_Fin.ktr"}))
    assert estimate_tokens(out) <= 4000, estimate_tokens(out)


async def test_describe_etl_organize_is_read_only_and_within_budget(tmp_path: Path) -> None:
    import shutil

    from etl_fixtures import LAYERED, PENTAHO

    from sentinel.etl import attach_etl

    root = tmp_path / "etl"
    shutil.copytree(PENTAHO, root)
    before = {p.relative_to(root).as_posix(): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}
    profile = make_profile({**LAYERED, "report_dir": (tmp_path / "reports").as_posix()})
    snapshot = attach_etl(snap(), profile, root)

    async def provide(schemas, categories=None):
        return snapshot

    async with Client(build_server(profile, Store(":memory:"), provide)) as client:
        await client.call_tool("run_audit", {})
        out = text(await client.call_tool("describe_object", {"name": "etl:organize"}))
    assert "plan hash: " in out and "read-only" in out and "kind|path|old|new|status" in out
    assert len(out.splitlines()) <= 40 + 8
    assert estimate_tokens(out) <= 4000, estimate_tokens(out)
    assert {p.relative_to(root).as_posix(): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()} == before


async def test_describe_dbt_and_python_etl_objects_within_budget(tmp_path: Path) -> None:
    from etl_fixtures import DBT_SHOP

    from sentinel.etl import attach_etl

    py_root = Path(__file__).parent / "fixtures" / "etl" / "python"
    profile = make_profile({"report_dir": (tmp_path / "reports").as_posix()})
    for root, name, expected in [
        (DBT_SHOP, "etl:models/staging/stg_orders.sql", "defines: staging.stg_orders"),
        (py_root, "etl:dag_orders.py", "airflow_dag"),
        (py_root, "etl:loader.py", "create_engine line 5|postgresql|db.example.com|yes"),
    ]:
        snapshot = attach_etl(snap(), profile, root)

        async def provide(schemas, categories=None, snapshot=snapshot):
            return snapshot

        async with Client(build_server(profile, Store(":memory:"), provide)) as client:
            await client.call_tool("run_audit", {})
            out = text(await client.call_tool("describe_object", {"name": name}))
        assert expected in out and "s3cr3t-pw" not in out, out
        assert estimate_tokens(out) <= 4000, estimate_tokens(out)


async def test_analysis_only_truncation_note_does_not_mention_export_report(tmp_path: Path) -> None:
    profile = make_profile({"report_dir": (tmp_path / "reports").as_posix(), "budgets": {"max_response_tokens": 500}})

    async def provide(schemas, categories=None):
        return huge_snapshot(50)

    async with Client(build_server(profile, Store(":memory:"), provide, analysis_only=True)) as client:
        audit = text(await client.call_tool("run_audit", {}))
        page = text(await client.call_tool("list_findings", {"limit": 100}))
    assert "truncated" in page and "narrower filters" in page
    assert "export_report" not in audit + page


def _catalog_profile(tmp_path: Path):
    return make_profile(
        {
            "report_dir": (tmp_path / "reports").as_posix(),
            "layers": [{"name": "trusted", "schema": "trusted"}],
            "conventions": {
                "applies_to_layers": ["trusted"],
                "view_prefix": "vw_",
                "concepts": {
                    "data": {"prefix": "dt_", "alternatives": ["data_"], "types": ["date"]},
                    "valor": {"prefix": "vl_", "alternatives": ["valor_"], "types": ["numeric"]},
                },
                "redundant_words": {"dt_": ["data"], "vl_": ["valor"]},
            },
        }
    )


def _catalog_snapshot(n: int = 400) -> Snapshot:
    return snap(
        *(
            table(
                f"trusted.tabela_{i:04d}",
                col("data_entrega", "date"),
                col("valor_total", "numeric"),
                col("dt_data_pedido", "date"),
                col("vl_valorfretecalculado", "numeric"),
                pk=(),
            )
            for i in range(n)
        )
    )


async def test_catalog_conventions_stays_within_budget(tmp_path: Path) -> None:
    snapshot = _catalog_snapshot()

    async def provide(schemas, categories=None):
        return snapshot

    async with Client(build_server(_catalog_profile(tmp_path), Store(":memory:"), provide)) as client:
        await client.call_tool("run_audit", {})
        summary = text(await client.call_tool("catalog_conventions", {}))
        assert estimate_tokens(summary) <= 600, estimate_tokens(summary)
        detail = text(await client.call_tool("catalog_conventions", {"aspect": "concept_prefix", "layer": "trusted"}))
        assert estimate_tokens(detail) <= 1200, estimate_tokens(detail)
        assert "next_cursor:" in detail
        cursor = detail.split("next_cursor: ")[1].split()[0]
        page2 = text(await client.call_tool("catalog_conventions", {"aspect": "concept_prefix", "layer": "trusted", "cursor": cursor}))
        assert estimate_tokens(page2) <= 1200 and page2 != detail
    print("catalog tokens", estimate_tokens(summary), estimate_tokens(detail))


async def test_catalog_many_sources_and_layers_within_budget(tmp_path: Path) -> None:
    layers = [f"l{i}" for i in range(6)]
    profile = make_profile(
        {
            "layers": [{"name": "raw", "schema": "raw"}] + [{"name": n, "schema": n} for n in layers],
            "conventions": {
                "applies_to_layers": layers,
                "view_prefix": "vw_",
                "concepts": {
                    "data": {"prefix": "dt_", "alternatives": ["data_"], "types": ["date"]},
                    "valor": {"prefix": "vl_", "alternatives": ["valor_"], "types": ["numeric"]},
                },
                "redundant_words": {"dt_": ["data"], "vl_": ["valor"]},
            },
            "sources": [{"name": f"source_number_{i:02d}", "tables": [f"raw.s{i}_*"]} for i in range(15)],
        }
    )
    tables = [table(f"raw.s{i}_t", col("Dado"), col("outroDado"), pk=()) for i in range(15)]
    tables += [
        table(f"{n}.t{j}", col("data_entrega", "date"), col("valor_total", "numeric"), col("dt_data_x", "date"), pk=())
        for n in layers
        for j in range(30)
    ]
    snapshot = snap(*tables)

    async def provide(schemas, categories=None):
        return snapshot

    async with Client(build_server(profile, Store(":memory:"), provide)) as client:
        await client.call_tool("run_audit", {})
        summary = text(await client.call_tool("catalog_conventions", {}))
        assert estimate_tokens(summary) <= 600, estimate_tokens(summary)
        assert "+10 more" in summary and "concept_prefix|l5|" in summary
        for aspect in ("concept_prefix", "redundancy", "word_separation", "name_style_columns", "table_names", "view_prefix"):
            detail = text(await client.call_tool("catalog_conventions", {"aspect": aspect}))
            assert estimate_tokens(detail) <= 1200, (aspect, estimate_tokens(detail))
