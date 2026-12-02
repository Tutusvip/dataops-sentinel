"""Command line interface: same engine as the MCP server, zero LLM tokens (CI-friendly)."""

from __future__ import annotations

import asyncio
import dataclasses
import os
from datetime import datetime
import sys
from pathlib import Path
from typing import Annotated

import typer
import yaml

from sentinel.dump import NO_NAME_NOTE, RESTORED_NOTE, dump_target, restored_profile
from sentinel.dump.inspect import inspect_dump
from sentinel.dump.restore import restored_database
from sentinel.budget import to_ascii
from sentinel.conventions import build_catalog
from sentinel.conventions.format import catalog_markdown, format_catalog_summary
from sentinel.db import dsn_from_env, dsn_target, snapshot_from_dsn
from sentinel.engine import check_sql, parse_categories, parse_csv, parse_severity, record_audit
from sentinel.errors import SentinelError
from sentinel.etl.organize.apply import apply_plan
from sentinel.etl.organize.format import ascii_safe, format_plan, result_row
from sentinel.etl.organize.plan import build_plan
from sentinel.etl import attach_etl, etl_only_snapshot, etl_target
from sentinel.formatting import format_diff, format_query_check, format_summary
from sentinel.history import resolve_pair
from sentinel.issues.consolidate import build_drafts
from sentinel.issues.sync import sync_issues
from sentinel.issues.trackers import make_tracker
from sentinel.log import configure_logging
from sentinel.models import Category
from sentinel.mcp_server import run_server
from sentinel.profile.loader import load_profile
from sentinel.report import FORMATS, write_report
from sentinel.rules import REGISTRY
from sentinel.store import Store
from sentinel.suggest import render_yaml, suggest_profile

app = typer.Typer(
    no_args_is_help=True,
    add_completion=False,
    help="DataOps Sentinel: read-only PostgreSQL governance audit (MCP server + CLI).",
)

etl_app = typer.Typer(no_args_is_help=True, add_completion=False, help="Audit ETL projects (Pentaho .ktr/.kjb, SQL scripts) without a database.")
app.add_typer(etl_app, name="etl")

ConfigOption = Annotated[
    Path | None,
    typer.Option("--config", "-c", help="sentinel.yaml (default: ./sentinel.yaml when present)"),
]


def _fail(exc: SentinelError) -> typer.Exit:
    typer.echo(f"error: {exc}", err=True)
    return typer.Exit(code=2)


def _safe_stdout() -> None:
    """Never crash on a non-UTF-8 console (e.g. cp1252 on Windows); not used by `serve`, whose stdout is MCP."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")  # type: ignore[union-attr]
        except (AttributeError, ValueError, OSError):
            pass


FromDumpOption = Annotated[
    Path | None,
    typer.Option("--from-dump", help="use the history of a pg_dump file's database instead of the live DSN (no restore)"),
]
NameOption = Annotated[
    str | None,
    typer.Option("--name", help="with --from-dump: history name for the dumped database (default: its name in the dump, else the file name)"),
]


def _dump_target(from_dump: Path | None, name: str | None) -> str | None:
    if name and from_dump is None:
        raise SentinelError("--name only works together with --from-dump; add --from-dump FILE or remove it")
    return None if from_dump is None else dump_target(inspect_dump(from_dump), from_dump, name)


@app.command()
def audit(
    config: ConfigOption = None,
    category: Annotated[str, typer.Option(help="CSV of NAM,STR,LAY,QRY,DAT,SEC,OPS,CUSTOM (default: all)")] = "",
    schema: Annotated[str, typer.Option(help="CSV of schemas to audit (default: all)")] = "",
    fmt: Annotated[str, typer.Option("--format", help="report format: md|json|html")] = "md",
    fail_on: Annotated[str, typer.Option("--fail-on", help="exit 1 if an open finding is at least this severe; NONE disables")] = "HIGH",
    from_dump: Annotated[Path | None, typer.Option("--from-dump", help="audit a pg_dump file (custom or plain SQL) restored into a throwaway local Docker Postgres")] = None,
    keep: Annotated[bool, typer.Option("--keep", help="with --from-dump: keep the restored container for inspection")] = False,
    pg_version: Annotated[int | None, typer.Option("--pg-version", min=13, help="with --from-dump: Postgres major version for the container (default: read from the dump)")] = None,
    name: NameOption = None,
) -> None:
    """Audit the database (or a backup file with --from-dump) and write a full report to disk."""
    _safe_stdout()
    configure_logging()
    try:
        if fmt not in FORMATS:
            raise SentinelError(f"unknown format '{fmt}'; use one of {', '.join(FORMATS)}")
        threshold = None if fail_on.strip().upper() == "NONE" else parse_severity(fail_on)
        if from_dump is None and (keep or pg_version is not None or name):
            raise SentinelError("--keep, --pg-version and --name only work together with --from-dump; add --from-dump FILE or remove them")
        profile = load_profile(config)
        categories = parse_categories(category)
        store = Store(profile.store_path)
        etl = bool(profile.etl.root) and (categories is None or Category.ETL in categories or Category.QRY in categories)
        if from_dump is None:
            dsn = dsn_from_env(profile)
            snapshot = asyncio.run(snapshot_from_dsn(dsn, profile, parse_csv(schema), categories))
            target = dsn_target(dsn)
        else:
            info = inspect_dump(from_dump)
            target = dump_target(info, from_dump, name)
            profile = restored_profile(profile)
            with restored_database(from_dump, keep=keep, pg_major=pg_version, info=info) as restored:
                snapshot = asyncio.run(snapshot_from_dsn(restored.dsn, profile, parse_csv(schema), categories))
            extra = (RESTORED_NOTE,) + restored.notes
            if not name and not info.dbname:
                extra += (NO_NAME_NOTE,)
            snapshot = dataclasses.replace(snapshot, notes=snapshot.notes + extra)
            shown = name or info.dbname
            if shown:
                snapshot = dataclasses.replace(snapshot, database=shown)
            if keep:
                typer.echo(f"kept container {restored.container}; inspect it with: docker exec -it {restored.container} psql -U postgres {restored.dbname}")
                typer.echo(f"remove it when done with: docker rm -f {restored.container}")
        if etl:
            snapshot = attach_etl(snapshot, profile)
        run_id = record_audit(store, profile, snapshot, categories=categories, target=target)
        typer.echo(format_summary(store, run_id))
        path = write_report(store, run_id, fmt, Path(profile.report_dir))
    except SentinelError as exc:
        raise _fail(exc) from exc
    typer.echo(f"report: {path}")
    if threshold is not None and store.query_findings(run_id, min_severity=threshold, limit=1)[1] > 0:
        raise typer.Exit(code=1)


@app.command()
def catalog(
    config: ConfigOption = None,
    fmt: Annotated[str, typer.Option("--format", help="catalog file format: md|json")] = "md",
) -> None:
    """Catalog the naming conventions in use (per layer and source) and write catalog-<timestamp>.md|json."""
    _safe_stdout()
    configure_logging()
    try:
        if fmt not in ("md", "json"):
            raise SentinelError(f"unknown format '{fmt}'; use md or json")
        profile = load_profile(config)
        dsn = dsn_from_env(profile)
        snapshot = asyncio.run(snapshot_from_dsn(dsn, profile, None, None))
        if profile.etl.root:
            snapshot = attach_etl(snapshot, profile)
        result = build_catalog(snapshot, profile)
        text = result.to_json() if fmt == "json" else catalog_markdown(result, snapshot.database)
        report_dir = Path(profile.report_dir)
        path = report_dir / f"catalog-{datetime.now().strftime('%Y%m%d-%H%M%S-%f')}.{fmt}"
        try:
            report_dir.mkdir(parents=True, exist_ok=True)
            path.write_text(to_ascii(text), encoding="utf-8")
        except OSError as exc:
            raise SentinelError(f"cannot write {path}: {exc}; set report_dir to a writable folder") from exc
    except SentinelError as exc:
        raise _fail(exc) from exc
    typer.echo(f"catalog: {path}")
    typer.echo(format_catalog_summary(result))


@etl_app.command("audit")
def etl_audit(
    folder: Annotated[Path | None, typer.Argument(help="ETL project folder (default: etl.root of sentinel.yaml)")] = None,
    config: ConfigOption = None,
    category: Annotated[str, typer.Option(help="CSV of categories to run (default: all)")] = "",
    fmt: Annotated[str, typer.Option("--format", help="report format: md|json|html")] = "md",
    fail_on: Annotated[str, typer.Option("--fail-on", help="exit 1 if an open finding is at least this severe; NONE disables")] = "HIGH",
) -> None:
    """Audit an ETL folder on its own (no database needed) and write a full report to disk."""
    _safe_stdout()
    configure_logging()
    try:
        if fmt not in FORMATS:
            raise SentinelError(f"unknown format '{fmt}'; use one of {', '.join(FORMATS)}")
        threshold = None if fail_on.strip().upper() == "NONE" else parse_severity(fail_on)
        profile = load_profile(config)
        root = folder if folder is not None else (Path(profile.etl.root) if profile.etl.root else None)
        if root is None:
            raise SentinelError("pass the ETL folder or set etl.root in sentinel.yaml")
        categories = parse_categories(category)
        store = Store(profile.store_path)
        snapshot = etl_only_snapshot(root, profile)
        run_id = record_audit(store, profile, snapshot, categories=categories, target=etl_target(root))
        typer.echo(format_summary(store, run_id))
        path = write_report(store, run_id, fmt, Path(profile.report_dir))
    except SentinelError as exc:
        raise _fail(exc) from exc
    typer.echo(f"report: {path}")
    if threshold is not None and store.query_findings(run_id, min_severity=threshold, limit=1)[1] > 0:
        raise typer.Exit(code=1)


@etl_app.command("organize")
def etl_organize(
    folder: Annotated[Path | None, typer.Argument(help="ETL project folder (default: etl.root of sentinel.yaml)")] = None,
    config: ConfigOption = None,
    relative_paths: Annotated[bool, typer.Option("--relative-paths", help="also rewrite job references to the renamed files as relative paths")] = False,
    apply: Annotated[bool, typer.Option("--apply", help="apply the safe items (backup zip first, rollback on failure); needs --plan-hash")] = False,
    plan_hash: Annotated[str, typer.Option("--plan-hash", help="hash printed by the dry run; apply refuses if the plan changed")] = "",
) -> None:
    """Plan (dry run) or apply safe renames in an ETL folder: step names, file casing, job paths, obsolete folders."""
    _safe_stdout()
    configure_logging()
    try:
        if apply and not plan_hash:
            raise SentinelError("--apply needs --plan-hash; run sentinel etl organize without --apply first and copy the hash it prints")
        if plan_hash and not apply:
            raise SentinelError("--plan-hash only works together with --apply; add --apply or remove it")
        profile = load_profile(config)
        root = folder if folder is not None else (Path(profile.etl.root) if profile.etl.root else None)
        if root is None:
            raise SentinelError("pass the ETL folder or set etl.root in sentinel.yaml")
        plan = build_plan(root, profile, relative_paths=relative_paths)
        if not apply:
            typer.echo(format_plan(plan, 200))
            typer.echo(f'apply with: sentinel etl organize "{ascii_safe(str(root))}" --apply --plan-hash {plan.hash}' + (" --relative-paths" if relative_paths else ""))
            return
        outcome = apply_plan(root, plan, plan_hash, profile, relative_paths=relative_paths)
    except SentinelError as exc:
        raise _fail(exc) from exc
    typer.echo("kind|path|old|new|status")
    for item, status in outcome.results:
        typer.echo(result_row(item, status))
    typer.echo(f"backup: {ascii_safe(str(outcome.backup))}")


@app.command()
def serve(
    config: ConfigOption = None,
    transport: Annotated[str, typer.Option(help="stdio | streamable-http")] = "stdio",
    host: str = "127.0.0.1",
    port: int = 8000,
    analysis_only: Annotated[
        bool, typer.Option("--analysis-only/--full", help="full (default) has all 9 tools; analysis-only hides export_report and the organize plan")
    ] = False,
) -> None:
    """Run the MCP server (stdio for local clients, streamable-http for shared use)."""
    configure_logging()
    try:
        run_server(load_profile(config), transport, host, port, analysis_only)
    except SentinelError as exc:
        raise _fail(exc) from exc


@app.command("profile")
def show_profile(config: ConfigOption = None) -> None:
    """Print the effective profile (built-in default merged with sentinel.yaml)."""
    _safe_stdout()
    try:
        profile = load_profile(config)
    except SentinelError as exc:
        raise _fail(exc) from exc
    typer.echo(yaml.safe_dump(profile.model_dump(mode="json", by_alias=True), sort_keys=False))


@app.command("check-query")
def check_query(
    sql: Annotated[str | None, typer.Argument(help="SQL to lint (or use --file)")] = None,
    file: Annotated[Path | None, typer.Option("--file", help="read the SQL from this file")] = None,
    config: ConfigOption = None,
    fail_on: Annotated[str, typer.Option("--fail-on", help="exit 1 if an issue is at least this severe; NONE disables")] = "HIGH",
) -> None:
    """Lint SQL with the QRY rules without touching the database."""
    _safe_stdout()
    try:
        if (sql is None) == (file is None):
            raise SentinelError("pass the SQL as an argument or with --file")
        threshold = None if fail_on.strip().upper() == "NONE" else parse_severity(fail_on)
        profile = load_profile(config)
        try:
            text = sql if file is None else file.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise SentinelError(f"cannot read {file}: {exc}; check the path and that it is UTF-8") from exc
        results = check_sql(text or "", profile)
    except SentinelError as exc:
        raise _fail(exc) from exc
    typer.echo(format_query_check(results))
    if threshold is not None and any(sev.rank <= threshold.rank for sev, _ in results):
        raise typer.Exit(code=1)


@app.command()
def diff(
    config: ConfigOption = None,
    a: Annotated[int, typer.Option("--a", help="older run id (default: the run before --b)")] = 0,
    b: Annotated[int, typer.Option("--b", help="newer run id (default: latest)")] = 0,
    from_dump: FromDumpOption = None,
    name: NameOption = None,
) -> None:
    """Show new, resolved and persistent findings between two audits."""
    _safe_stdout()
    configure_logging()
    try:
        profile = load_profile(config)
        store = Store(profile.store_path)
        target = _dump_target(from_dump, name)
        if from_dump is None:
            dsn = os.environ.get(profile.connection.dsn_env, "").strip()
            target = dsn_target(dsn) if dsn else None

        older, newer = resolve_pair(store, target, a, b, "cli")
        text = format_diff(store.diff_runs(older, newer))
    except SentinelError as exc:
        raise _fail(exc) from exc
    typer.echo(text)


@app.command()
def issues(
    config: ConfigOption = None,
    run: Annotated[int, typer.Option("--run", help="run id (default: latest of this database)")] = 0,
    apply: Annotated[bool, typer.Option("--apply", help="create/update issues in the tracker (default: dry run)")] = False,
    from_dump: FromDumpOption = None,
    name: NameOption = None,
) -> None:
    """Consolidate recurring findings into Jira/GitHub issues (dry run unless --apply)."""
    _safe_stdout()
    configure_logging()
    tracker = None
    try:
        if run < 0:
            raise SentinelError("run ids are positive; omit --run to use the latest run")
        profile = load_profile(config)
        store = Store(profile.store_path)
        target = _dump_target(from_dump, name)
        if from_dump is None:
            dsn = os.environ.get(profile.connection.dsn_env, "").strip()
            if not dsn and run <= 0:
                raise SentinelError(
                    f"set {profile.connection.dsn_env} or pass --run N so Sentinel knows which database's findings to sync"
                )
            target = dsn_target(dsn) if dsn else None
        run_id = run if run > 0 else store.latest_run_id(target)
        info = store.get_run(run_id) if run_id else None
        if info is None or info.status != "completed":
            raise SentinelError(
                f"run {run} not found or not completed; pass a run id from sentinel audit output "
                "or the report file name (sentinel-run-<id>.md)"
                if run > 0
                else "No completed audit yet. Run sentinel audit first."
            )
        if target is not None and info.target is not None and info.target != target:
            raise SentinelError(f"run {run_id} belongs to a different database")
        typer.echo(f"run {run_id} on {info.database or 'unknown'} (target {(info.target or 'local')[:8]})")
        report = write_report(store, run_id, "md", Path(profile.report_dir))
        drafts = build_drafts(store, run_id, profile, str(report))
        tracker = make_tracker(profile) if apply else None
        sync_issues(
            drafts,
            tracker,
            apply=apply,
            run_id=run_id,
            database=info.database or "unknown",
            on_result=lambda r: typer.echo(f"{r.action}|{r.key or '-'}|{r.label}|{r.title}"),
        )
    except SentinelError as exc:
        raise _fail(exc) from exc
    finally:
        if tracker is not None:
            tracker.close()
    if not drafts:
        typer.echo(f"no recurring findings at or above {profile.issues.min_severity}")
    elif not apply:
        typer.echo(f"dry run: pass --apply to create/update issues in {profile.issues.provider}")


@app.command("suggest-profile")
def suggest_profile_cmd(
    config: ConfigOption = None,
    output: Annotated[Path, typer.Option("--output", "-o", help="where to write the suggested profile")] = Path("sentinel.suggested.yaml"),
    schema: Annotated[str, typer.Option(help="CSV of schemas to inspect (default: all)")] = "",
    force: Annotated[bool, typer.Option("--force", help="overwrite the output file if it exists")] = False,
) -> None:
    """Infer naming conventions and layers from the database and write a starter profile."""
    _safe_stdout()
    configure_logging()
    try:
        if output.is_dir():
            raise SentinelError(f"{output} is a directory; pass a file path")
        if output.exists() and not force:
            raise SentinelError(f"{output} exists; pass --force to overwrite")
        profile = load_profile(config)
        dsn = dsn_from_env(profile)
        snapshot = asyncio.run(snapshot_from_dsn(dsn, profile, parse_csv(schema), None))
        data, reasons = suggest_profile(snapshot)
        text = render_yaml(data, reasons, snapshot.database)
        try:
            output.write_text(text, encoding="utf-8")
        except OSError as exc:
            raise SentinelError(f"cannot write {output}: {exc}; choose a writable path with -o") from exc
    except SentinelError as exc:
        raise _fail(exc) from exc
    typer.echo(f"wrote {output}")
    for reason in reasons:
        typer.echo(f"- {reason}")


@app.command("rules")
def list_rules() -> None:
    """List built-in rules: id, default severity, rationale."""
    _safe_stdout()
    for spec in REGISTRY.values():
        typer.echo(f"{spec.id}\t{spec.severity}\t{spec.rationale}")
