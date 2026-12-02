"""MCP server: thin, token-budgeted tools over the engine and the store.

No `from __future__ import annotations` here: the MCP SDK resolves the `Context`
annotation at runtime to inject it and keep it out of the tool schema.
"""

import os
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from pathlib import Path

import anyio.to_thread
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from sentinel import __version__
from sentinel.budget import TRUNCATION_NOTE, TRUNCATION_NOTE_ANALYSIS, CallLimiter, clip, estimate_tokens, to_ascii
from sentinel.conventions import Catalog, build_catalog
from sentinel.conventions.format import format_catalog_detail, format_catalog_summary
from sentinel.db import dsn_from_env, dsn_target, snapshot_from_dsn
from sentinel.engine import check_sql, parse_categories, parse_csv, parse_severity, record_audit, rule_rationale
from sentinel.errors import SentinelError
from sentinel.etl import attach_etl, etl_only_snapshot, etl_target
from sentinel.formatting import (
    format_diff,
    format_explain,
    format_findings_page,
    format_object,
    format_profile,
    format_query_check,
    format_summary,
)
from sentinel.history import resolve_pair
from sentinel.models import Category, Snapshot
from sentinel.profile.schema import Profile
from sentinel.report import write_report
from sentinel.store import Store

INSTRUCTIONS = (
    "Read-only governance audit of a PostgreSQL database (naming, structure, layers, queries, data, security, operations). "
    "Flow: run_audit -> list_findings (filter by min_severity/category/object) -> explain_finding for "
    "the reason and suggested fix SQL. Never page through everything: call export_report for the full "
    "report. compare_runs diffs two audits. check_query lints SQL without running it. Sentinel never changes the database; fixes are suggestions for a human to review."
)


INSTRUCTIONS_ANALYSIS_ONLY = (
    "Read-only governance audit of a PostgreSQL database and its ETL (naming, structure, layers, queries, data, security, operations). "
    "The server only analyses the database and ETL and never changes anything. "
    "Flow: run_audit -> list_findings (filter by min_severity/category/object) -> explain_finding for "
    "the reason and suggested fix SQL. Narrow list_findings filters instead of paging everything. "
    "compare_runs diffs two audits. check_query lints SQL without running it. Fixes are suggestions for a human to review."
)


def session_key_of(ctx: Context) -> str:
    """Key the call limit per client session.

    mcp 2.x builds a new ServerSession and Connection per request, so object identity is
    useless. HTTP sessions expose a session_id; stdio (and in-memory) serve exactly one
    client per process, so a constant key is the session.
    """
    connection = getattr(getattr(ctx, "session", None), "_connection", None)  # no public accessor in mcp 2.3
    return getattr(connection, "session_id", None) or "process"


_CATALOG_CACHE_SIZE = 4
_NO_ETL_NOTE = "ETL not in this snapshot; raw sources from names only"

SnapshotProvider = Callable[[list[str] | None, set[Category] | None], Awaitable[Snapshot]]


def build_server(
    profile: Profile,
    store: Store,
    provide_snapshot: SnapshotProvider,
    target_of: Callable[[], str | None] = lambda: None,
    analysis_only: bool = False,
) -> MCPServer:
    budgets = profile.budgets
    catalog_cache: OrderedDict[int, Catalog] = OrderedDict()  # run_id -> catalog, newest last
    limiter = CallLimiter(budgets.max_tool_calls_per_session, export_hint=not analysis_only)
    server = MCPServer("dataops-sentinel", instructions=INSTRUCTIONS_ANALYSIS_ONLY if analysis_only else INSTRUCTIONS, version=__version__)

    def check_target(run_id: int, run_target: str | None) -> None:
        current = target_of()
        if current is not None and run_target is not None and run_target != current:
            raise SentinelError(f"run {run_id} belongs to a different database or ETL folder")

    def resolve_run(run_id: int) -> int:
        if run_id > 0:
            run = store.get_run(run_id)
            if run is None or run.status != "completed":
                raise SentinelError(f"run {run_id} not found or not completed")
            check_target(run_id, run.target)
            return run_id
        latest = store.latest_run_id(target_of())
        if latest is None:
            raise SentinelError("No completed audit yet. Call run_audit first.")
        return latest

    async def guarded(ctx: Context, tool: str, body: Callable[[], Awaitable[str]], *, limited: bool = True) -> str:
        session_key = session_key_of(ctx)
        started = time.perf_counter()
        text, truncated, failed = "", False, False
        note = TRUNCATION_NOTE_ANALYSIS if analysis_only else TRUNCATION_NOTE
        try:
            if limited:
                limiter.hit(session_key)
            text, clipped = clip(to_ascii(await body()), budgets.max_response_tokens, note)
            truncated = clipped or note in text
            return text
        except SentinelError as exc:
            failed, text = True, to_ascii(str(exc))
            raise ToolError(text) from exc
        except Exception:
            failed = True
            raise
        finally:
            store.log_tool_call(
                session_key,
                tool,
                (time.perf_counter() - started) * 1000,
                estimate_tokens(text),
                truncated,
                failed,
            )

    @server.tool(
        description="Audit the database (read-only). categories: CSV of NAM,STR,LAY,QRY,DAT,SEC,OPS,CUSTOM; schemas: CSV. "
        "Empty = all. Returns run_id, counts and top findings.",
        structured_output=False,
    )
    async def run_audit(ctx: Context, categories: str = "", schemas: str = "") -> str:
        async def body() -> str:
            selected = parse_categories(categories)
            snapshot = await provide_snapshot(parse_csv(schemas), selected)
            return format_summary(
                store,
                record_audit(store, profile, snapshot, categories=selected, target=target_of()),
                export_hint=not analysis_only,
            )

        return await guarded(ctx, "run_audit", body)

    @server.tool(
        description="Page findings. run_id 0 = latest. Filters: min_severity (CRITICAL..INFO), category, "
        "object (substring). Pass next_cursor to continue.",
        structured_output=False,
    )
    async def list_findings(
        ctx: Context,
        run_id: int = 0,
        min_severity: str = "",
        category: str = "",
        object: str = "",
        limit: int = 0,
        cursor: str = "",
    ) -> str:
        async def body() -> str:
            resolved = resolve_run(run_id)
            categories = parse_categories(category)
            if categories is not None and len(categories) > 1:
                raise SentinelError("pass one category at a time")
            size = max(1, min(limit or budgets.default_page_size, budgets.max_page_size))
            return format_findings_page(
                store,
                resolved,
                min_severity=parse_severity(min_severity),
                category=next(iter(categories)).value if categories else None,
                object_like=object.strip() or None,
                limit=size,
                cursor=cursor or None,
                max_tokens=budgets.max_response_tokens,
                export_hint=not analysis_only,
            )

        return await guarded(ctx, "list_findings", body)

    @server.tool(description="Why a finding matters and the suggested fix SQL.", structured_output=False)
    async def explain_finding(ctx: Context, finding_id: int) -> str:
        async def body() -> str:
            finding = store.get_finding(finding_id)
            if finding is None:
                raise SentinelError(f"finding {finding_id} not found; ids come from list_findings")
            run = store.get_run(finding.run_id)
            check_target(finding.run_id, run.target if run else None)
            return format_explain(finding, rule_rationale(finding.rule_id, profile))

        return await guarded(ctx, "explain_finding", body)

    @server.tool(
        description="Columns, indexes, FKs, layer and open findings of a table/view (name or schema.name) "
        "or etl:<path> from the audit snapshot. run_id 0 = latest.",
        structured_output=False,
    )
    async def describe_object(ctx: Context, name: str, run_id: int = 0) -> str:
        async def body() -> str:
            resolved = resolve_run(run_id)
            snapshot = store.get_snapshot(resolved)
            if snapshot is None:
                raise SentinelError(f"run {resolved} has no snapshot")
            return format_object(snapshot, name.strip(), store, resolved, profile, allow_organize=not analysis_only)

        return await guarded(ctx, "describe_object", body)

    if not analysis_only:

        @server.tool(
            description="Write the full report (md|json|html) to disk and return only its path. run_id 0 = latest.",
            structured_output=False,
        )
        async def export_report(ctx: Context, run_id: int = 0, format: str = "md") -> str:
            async def body() -> str:
                path = write_report(store, resolve_run(run_id), format.strip().lower(), Path(profile.report_dir))
                return f"report written: {path.resolve()}"

            # exempt from the session call limit: it is the escape hatch the limit message points to
            return await guarded(ctx, "export_report", body, limited=False)

    @server.tool(description="Effective profile: layers, disabled rules, overrides, budgets.", structured_output=False)
    async def get_profile(ctx: Context) -> str:
        async def body() -> str:
            return format_profile(profile)

        return await guarded(ctx, "get_profile", body)

    @server.tool(
        description="Naming conventions in use per layer/source, adherence to the profile standard, suggested renames. "
        "Filters: aspect, layer, source, cursor.",
        structured_output=False,
    )
    async def catalog_conventions(ctx: Context, aspect: str = "", layer: str = "", source: str = "", cursor: str = "") -> str:
        async def body() -> str:
            resolved = resolve_run(0)
            snapshot = store.get_snapshot(resolved)
            if snapshot is None:
                raise SentinelError(f"run {resolved} has no snapshot; call run_audit first")
            catalog = catalog_cache.get(resolved)
            if catalog is None:
                catalog = await anyio.to_thread.run_sync(build_catalog, snapshot, profile)
                catalog_cache[resolved] = catalog
                while len(catalog_cache) > _CATALOG_CACHE_SIZE:
                    catalog_cache.popitem(last=False)
            if not (aspect or layer or source or cursor):
                text = format_catalog_summary(catalog)
            else:
                text = format_catalog_detail(
                    catalog, aspect.strip(), layer.strip(), source.strip(), cursor or None,
                    max_tokens=min(1200, budgets.max_response_tokens), page_size=budgets.default_page_size,
                )
            if snapshot.etl is None and any(src.connections for src in profile.sources):
                text += "\n" + _NO_ETL_NOTE
            return text

        return await guarded(ctx, "catalog_conventions", body)

    @server.tool(
        description="Lint SQL without running it (QRY rules). Uses indexes from this database's latest audit when available.",
        structured_output=False,
    )
    async def check_query(ctx: Context, sql: str) -> str:
        async def body() -> str:
            target = target_of()
            # unknown target: any snapshot could belong to another database, so give no index hints
            latest = store.latest_run_id(target) if target is not None else None
            snapshot = store.get_snapshot(latest) if latest is not None else None
            indexed = snapshot.indexed_leading_columns if snapshot is not None else None
            return format_query_check(check_sql(sql, profile, indexed))

        return await guarded(ctx, "check_query", body)

    @server.tool(
        description="Diff two audits of this database (0 = latest and the one before): new, resolved, persistent findings.",
        structured_output=False,
    )
    async def compare_runs(ctx: Context, run_a: int = 0, run_b: int = 0) -> str:
        async def body() -> str:
            a, b = resolve_pair(store, target_of(), run_a, run_b, "mcp")
            return format_diff(store.diff_runs(a, b))

        return await guarded(ctx, "compare_runs", body)

    return server


def run_server(
    profile: Profile, transport: str = "stdio", host: str = "127.0.0.1", port: int = 8000, analysis_only: bool = False
) -> None:
    store = Store(profile.store_path)

    def has_dsn() -> bool:
        return bool(os.environ.get(profile.connection.dsn_env, "").strip())

    async def provide(schemas: list[str] | None, categories: set[Category] | None) -> Snapshot:
        etl_wanted = bool(profile.etl.root) and (categories is None or Category.ETL in categories or Category.QRY in categories)
        if not has_dsn() and profile.etl.root:
            return etl_only_snapshot(Path(profile.etl.root), profile)
        snapshot = await snapshot_from_dsn(dsn_from_env(profile), profile, schemas, categories)
        return attach_etl(snapshot, profile) if etl_wanted else snapshot

    def target_of() -> str | None:
        dsn = os.environ.get(profile.connection.dsn_env, "").strip()
        if dsn:
            return dsn_target(dsn)
        return etl_target(Path(profile.etl.root)) if profile.etl.root else None

    server = build_server(profile, store, provide, target_of, analysis_only)
    if transport == "stdio":
        server.run("stdio")
    elif transport == "streamable-http":
        server.run("streamable-http", host=host, port=port)
    else:
        raise SentinelError("transport must be 'stdio' or 'streamable-http'")
