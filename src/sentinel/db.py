"""Read-only PostgreSQL connections. Sentinel never writes to the audited database."""

from __future__ import annotations

import dataclasses
import hashlib
import os
from urllib.parse import urlsplit

import asyncpg

from sentinel.collectors.catalog import collect_snapshot
from sentinel.collectors.data import collect_data_checks
from sentinel.errors import SentinelError, describe_error
from sentinel.models import SENTINEL_MARKER, Category, Snapshot
from sentinel.profile.schema import Profile


_describe = describe_error  # re-exported name kept for existing callers and tests


def dsn_from_env(profile: Profile) -> str:
    name = profile.connection.dsn_env
    dsn = os.environ.get(name, "").strip()
    if not dsn:
        raise SentinelError(
            f"Set the {name} environment variable to a PostgreSQL DSN, "
            "e.g. postgresql://sentinel_ro:PASSWORD@localhost:5432/mydb"
        )
    return dsn


def dsn_target(dsn: str) -> str:
    """Stable identity of the audited database (host:port/dbname); never includes credentials."""
    try:
        parts = urlsplit(dsn)
        host = (parts.hostname or "").lower()
        port = parts.port or 5432
    except ValueError:
        host, port, parts = "", 5432, urlsplit("")
    ident = f"{host}:{port}/{parts.path.lstrip('/')}"
    return hashlib.sha256(ident.encode()).hexdigest()[:16]


def tag(sql: str) -> str:
    return sql if sql.startswith(SENTINEL_MARKER) else f"{SENTINEL_MARKER} {sql}"


class _TaggedConnection(asyncpg.Connection):
    """Marks every statement so pg_stat_statements can tell Sentinel's own queries from the workload."""

    async def execute(self, query, *args, **kwargs):
        return await super().execute(tag(query), *args, **kwargs)

    async def fetch(self, query, *args, **kwargs):
        return await super().fetch(tag(query), *args, **kwargs)

    async def fetchval(self, query, *args, **kwargs):
        return await super().fetchval(tag(query), *args, **kwargs)

    async def fetchrow(self, query, *args, **kwargs):
        return await super().fetchrow(tag(query), *args, **kwargs)


async def connect_readonly(dsn: str, statement_timeout_ms: int) -> asyncpg.Connection:
    try:
        return await asyncpg.connect(
            dsn,
            timeout=10,
            connection_class=_TaggedConnection,
            server_settings={
                "default_transaction_read_only": "on",
                "statement_timeout": str(statement_timeout_ms),
                "application_name": "dataops-sentinel",
            },
        )
    except (OSError, ValueError, asyncpg.PostgresError, asyncpg.InterfaceError) as exc:
        raise SentinelError(f"Could not connect to PostgreSQL ({_describe(exc)})") from exc


async def snapshot_from_dsn(
    dsn: str,
    profile: Profile,
    schemas: list[str] | None = None,
    categories: set[Category] | None = None,
) -> Snapshot:
    conn = await connect_readonly(dsn, profile.budgets.db_statement_timeout_ms)
    try:
        snap = await collect_snapshot(
            conn,
            schemas=schemas,
            ignore_schemas=profile.ignore_schemas,
            workload_top_n=profile.queries.workload_top_n,
        )
        if (profile.data.enabled or profile.relationships) and (categories is None or Category.DAT in categories):
            checks, notes = await collect_data_checks(conn, snap, profile.data, profile.relationships)
            snap = dataclasses.replace(snap, data_checks=tuple(checks), notes=snap.notes + tuple(notes))
        return snap
    except (asyncpg.PostgresError, asyncpg.InterfaceError, OSError) as exc:
        raise SentinelError(f"Catalog query failed ({_describe(exc)})") from exc
    finally:
        await conn.close()
