import re
from pathlib import Path

from factories import bad_snapshot, make_profile
from mcp.client import Client

from sentinel.mcp_server import build_server, session_key_of
from sentinel.store import Store

EXPECTED_TOOLS = {
    "run_audit",
    "list_findings",
    "explain_finding",
    "describe_object",
    "export_report",
    "get_profile",
    "check_query",
    "compare_runs",
    "catalog_conventions",
}


asked: list = []


def _server(tmp_path: Path, store: Store | None = None, target: str | None = None, **budgets: int):
    data = {"report_dir": (tmp_path / "reports").as_posix()}
    if budgets:
        data["budgets"] = budgets
    store = store or Store(":memory:")

    async def provide(schemas, categories=None):
        asked.append(categories)
        return bad_snapshot()

    return build_server(make_profile(data), store, provide, lambda: target), store


def text(result) -> str:
    return result.content[0].text


async def test_exposes_exactly_the_expected_tools(tmp_path: Path) -> None:
    server, _ = _server(tmp_path)
    async with Client(server) as client:
        tools = (await client.list_tools()).tools
    assert {t.name for t in tools} == EXPECTED_TOOLS
    for tool in tools:
        assert tool.output_schema is None  # structured_output=False keeps the schema small


async def test_tools_ask_for_an_audit_first(tmp_path: Path) -> None:
    server, _ = _server(tmp_path)
    async with Client(server) as client:
        for tool, args in [("list_findings", {}), ("describe_object", {"name": "orders"}), ("export_report", {})]:
            result = await client.call_tool(tool, args)
            assert result.is_error, tool
            assert "Call run_audit first" in text(result)


async def test_audit_then_drill_down(tmp_path: Path) -> None:
    server, store = _server(tmp_path)
    async with Client(server) as client:
        audit = await client.call_tool("run_audit", {})
        assert not audit.is_error
        assert text(audit).startswith("run 1;")

        page = text(await client.call_tool("list_findings", {"limit": 2}))
        cursor = re.search(r"next_cursor: (\S+)", page).group(1)
        page2 = text(await client.call_tool("list_findings", {"limit": 2, "cursor": cursor}))
        assert "showing from #3" in page2

        first_id = int(page.splitlines()[2].split("|")[0])
        explain = text(await client.call_tool("explain_finding", {"finding_id": first_id}))
        assert "why:" in explain

        described = text(await client.call_tool("describe_object", {"name": "orders"}))
        assert described.startswith("app.orders; table")

        report = text(await client.call_tool("export_report", {"format": "html"}))
        assert Path(report.removeprefix("report written: ")).exists()

        assert "budgets:" in text(await client.call_tool("get_profile", {}))
    assert store.count_tool_calls() == 7


async def test_bad_inputs_get_instructive_errors(tmp_path: Path) -> None:
    server, _ = _server(tmp_path)
    async with Client(server) as client:
        await client.call_tool("run_audit", {})
        cases = [
            ("list_findings", {"min_severity": "URGENT"}, "valid: CRITICAL, HIGH"),
            ("list_findings", {"category": "XYZ"}, "Unknown category XYZ"),
            ("list_findings", {"category": "NAM,STR"}, "one category"),
            ("list_findings", {"cursor": "garbage!"}, "invalid cursor"),
            ("list_findings", {"run_id": 42}, "run 42 not found"),
            ("explain_finding", {"finding_id": 9999}, "finding 9999 not found"),
            ("describe_object", {"name": "ordrs"}, "did you mean"),
            ("export_report", {"format": "pdf"}, "use one of md, json, html"),
            ("run_audit", {"categories": "FOO"}, "Unknown category FOO"),
        ]
        for tool, args, expected in cases:
            result = await client.call_tool(tool, args)
            assert result.is_error, (tool, args)
            assert expected in text(result), (tool, text(result))


async def test_session_call_limit_stops_runaway_agents(tmp_path: Path) -> None:
    server, store = _server(tmp_path, max_tool_calls_per_session=2)
    async with Client(server) as client:
        assert not (await client.call_tool("get_profile", {})).is_error
        assert not (await client.call_tool("get_profile", {})).is_error
        blocked = await client.call_tool("get_profile", {})
        assert blocked.is_error
        assert "limit of 2 calls" in text(blocked)
    assert store.count_tool_calls() == 3


def test_session_key_never_raises_on_unexpected_context_shapes() -> None:
    class Bare:
        session = object()  # no _connection attribute

    class NoSession:
        pass

    assert session_key_of(Bare()) == "process"  # type: ignore[arg-type]
    assert session_key_of(NoSession()) == "process"  # type: ignore[arg-type]


async def test_export_report_still_works_after_the_session_limit_trips(tmp_path: Path) -> None:
    server, store = _server(tmp_path, max_tool_calls_per_session=1)
    async with Client(server) as client:
        assert not (await client.call_tool("run_audit", {})).is_error
        blocked = await client.call_tool("get_profile", {})
        assert blocked.is_error
        assert "export_report" in text(blocked)
        exported = await client.call_tool("export_report", {})
        assert not exported.is_error, text(exported)
    assert store.count_tool_calls() == 3


async def test_runs_are_scoped_to_the_audited_database(tmp_path: Path) -> None:
    store = Store(":memory:")
    server_a, _ = _server(tmp_path, store=store, target="A")
    server_b, _ = _server(tmp_path, store=store, target="B")
    async with Client(server_a) as a:
        assert not (await a.call_tool("run_audit", {})).is_error
        page = text(await a.call_tool("list_findings", {}))
        first_id = int(page.splitlines()[2].split("|")[0])
    async with Client(server_b) as b:
        listed = await b.call_tool("list_findings", {})
        assert listed.is_error
        assert "No completed audit yet. Call run_audit first." in text(listed)
        explained = await b.call_tool("explain_finding", {"finding_id": first_id})
        assert explained.is_error
        assert "different database" in text(explained)
        explicit = await b.call_tool("list_findings", {"run_id": 1})
        assert "different database" in text(explicit)


async def test_check_query_uses_latest_audit_indexes(tmp_path: Path) -> None:
    server, _ = _server(tmp_path)
    async with Client(server) as client:
        clean = text(await client.call_tool("check_query", {"sql": "SELECT id FROM app.orders WHERE id = 1"}))
        assert clean == "query: no issues"
        bad = text(await client.call_tool("check_query", {"sql": "DELETE FROM app.orders"}))
        assert bad.startswith("query: 1 issue(s)")
        assert "QRY_UPDATE_DELETE_NO_WHERE|CRITICAL|" in bad
        empty = await client.call_tool("check_query", {"sql": " "})
        assert empty.is_error and "sql is empty" in text(empty)


async def test_check_query_index_hints_only_for_a_known_target(tmp_path: Path) -> None:
    sql = "SELECT order_id FROM app.orders WHERE lower(status) = 'x'"
    known, _ = _server(tmp_path, target="db1")
    async with Client(known) as client:
        assert not (await client.call_tool("run_audit", {})).is_error
        assert "QRY_FUNCTION_ON_INDEXED_COLUMN" in text(await client.call_tool("check_query", {"sql": sql}))
    unknown, _ = _server(tmp_path, target=None)
    async with Client(unknown) as client:
        assert not (await client.call_tool("run_audit", {})).is_error
        assert text(await client.call_tool("check_query", {"sql": sql})) == "query: no issues"


async def test_run_audit_passes_parsed_categories_to_the_provider(tmp_path: Path) -> None:
    server, _ = _server(tmp_path)
    asked.clear()
    async with Client(server) as client:
        await client.call_tool("run_audit", {"categories": "STR,DAT"})
        await client.call_tool("run_audit", {})
    assert {c.value for c in asked[0]} == {"STR", "DAT"}
    assert asked[1] is None


async def test_compare_runs(tmp_path: Path) -> None:
    server, _ = _server(tmp_path)
    async with Client(server) as client:
        await client.call_tool("run_audit", {})
        only_one = await client.call_tool("compare_runs", {})
        assert only_one.is_error and "only one audit" in text(only_one)
        await client.call_tool("run_audit", {})
        diff = text(await client.call_tool("compare_runs", {}))
        assert diff.startswith("runs 1 -> 2: 0 new; 0 resolved;")


async def test_describe_object_etl_and_etl_only_audit(tmp_path: Path, monkeypatch) -> None:
    import sentinel.mcp_server as mcp_server
    from etl_fixtures import LAYERED, PENTAHO

    monkeypatch.delenv("SENTINEL_DSN", raising=False)
    profile = make_profile({**LAYERED, "report_dir": (tmp_path / "reports").as_posix(), "etl": {"root": str(PENTAHO)}})
    store = Store(":memory:")
    captured = {}
    real = mcp_server.build_server

    def spy(profile, store, provide, target_of, *args):
        captured["provide"], captured["target_of"] = provide, target_of
        return real(profile, store, provide, target_of, *args)

    monkeypatch.setattr(mcp_server, "build_server", spy)
    monkeypatch.setattr(mcp_server.MCPServer, "run", lambda self, *a, **k: None)
    mcp_server.run_server(profile)
    from sentinel.etl import etl_target

    assert captured["target_of"]() == etl_target(PENTAHO)
    server = real(profile, store, captured["provide"], captured["target_of"])
    async with Client(server) as client:
        audit = await client.call_tool("run_audit", {})
        assert not audit.is_error, text(audit)
        out = text(await client.call_tool("describe_object", {"name": "etl:TRUSTED/HANA_TRUSTED_Fin.ktr"}))
        assert "writes (table|mode|step): trusted.fatura|truncate_insert|TRUSTED 1" in out
        assert "Encrypted" not in out
        job = text(await client.call_tool("describe_object", {"name": "etl:JOBS/CARGA.kjb"}))
        assert "NOT FOUND" in job and "logging: no" in job
        bad = await client.call_tool("describe_object", {"name": "etl:TRUSTED/HANA_TRUSTED_Fn.ktr"})
        assert bad.is_error and "did you mean" in text(bad)


async def test_describe_etl_without_etl_in_audit(tmp_path: Path) -> None:
    server, _ = _server(tmp_path)
    async with Client(server) as client:
        await client.call_tool("run_audit", {})
        res = await client.call_tool("describe_object", {"name": "etl:x.ktr"})
    assert res.is_error and "this audit has no ETL" in text(res)


def _analysis_server(tmp_path: Path, **budgets: int):
    data = {"report_dir": (tmp_path / "reports").as_posix()}
    if budgets:
        data["budgets"] = budgets

    async def provide(schemas, categories=None):
        return bad_snapshot()

    return build_server(make_profile(data), Store(":memory:"), provide, analysis_only=True)


async def test_analysis_only_hides_export_report(tmp_path: Path) -> None:
    async with Client(_analysis_server(tmp_path)) as client:
        names = {t.name for t in (await client.list_tools()).tools}
        assert names == EXPECTED_TOOLS - {"export_report"} and len(names) == 8


async def test_analysis_only_responses_never_mention_export_report(tmp_path: Path) -> None:
    async with Client(_analysis_server(tmp_path, max_tool_calls_per_session=3)) as client:
        audit = text(await client.call_tool("run_audit", {}))
        page = text(await client.call_tool("list_findings", {}))
        await client.call_tool("get_profile", {})
        blocked2 = await client.call_tool("get_profile", {})
        assert blocked2.is_error and "limit of 3 calls" in text(blocked2)
        for out in (audit, page, text(blocked2)):
            assert "export_report" not in out, out


async def test_analysis_only_refuses_the_organize_plan(tmp_path: Path) -> None:
    from etl_fixtures import LAYERED, PENTAHO

    from sentinel.etl import attach_etl

    profile = make_profile({**LAYERED, "report_dir": (tmp_path / "reports").as_posix()})
    snapshot = attach_etl(bad_snapshot(), profile, PENTAHO)

    async def provide(schemas, categories=None):
        return snapshot

    for analysis_only, ok in ((True, False), (False, True)):
        async with Client(build_server(profile, Store(":memory:"), provide, analysis_only=analysis_only)) as client:
            await client.call_tool("run_audit", {})
            res = await client.call_tool("describe_object", {"name": "etl:organize"})
            assert res.is_error != ok
            if not ok:
                assert "not available in analysis-only mode" in text(res) and "sentinel etl organize" in text(res)


async def test_responses_are_ascii_only(tmp_path: Path) -> None:
    from sentinel.budget import to_ascii

    assert to_ascii("a—b “x”… ação z 中") == 'a-b "x"... acao z ?'
    from etl_fixtures import LAYERED, PENTAHO

    from sentinel.etl import attach_etl

    profile = make_profile({**LAYERED, "report_dir": (tmp_path / "reports").as_posix()})
    snapshot = attach_etl(bad_snapshot(), profile, PENTAHO)
    assert snapshot.etl is not None

    async def provide(schemas, categories=None):
        return snapshot

    async with Client(build_server(profile, Store(":memory:"), provide, analysis_only=True)) as client:
        await client.call_tool("run_audit", {})
        res = await client.call_tool("describe_object", {"name": "etl:café—x.ktr"})
        assert res.is_error
        assert text(res).isascii(), text(res)
