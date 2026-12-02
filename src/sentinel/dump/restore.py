"""Restore a pg_dump file into a throwaway local Postgres container (Docker CLI only).

Security: the random password is passed in argv only and is redacted from anything
that reaches an exception message or a log line. The container binds 127.0.0.1.
"""

from __future__ import annotations

import logging
import re
import secrets
import socket
import subprocess
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

from sentinel.dump.inspect import DumpInfo, inspect_dump, roles_from_sql
from sentinel.errors import SentinelError

log = logging.getLogger("sentinel.dump")

Runner = Callable[[list[str], float], "subprocess.CompletedProcess[str]"]

DB = "restored"
READY_TRIES = 90
_PG_RESTORE_ERRORS = re.compile(r"errors ignored on restore:\s*(\d+)")


def default_runner(args: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - argument list, no shell
        args,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


@dataclass(frozen=True)
class Restored:
    dsn: str
    container: str
    notes: tuple[str, ...] = ()
    dbname: str = "restored"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _tail(text: str, pw: str, limit: int = 400) -> str:
    clean = (text or "").replace(pw, "***").strip()
    clean = clean.encode("ascii", "replace").decode()
    return clean[-limit:]


def _quote_role(role: str) -> str:
    return '"' + role.replace('"', '""') + '"'


@contextmanager
def restored_database(
    path: Path,
    *,
    keep: bool = False,
    pg_major: int | None = None,
    info: DumpInfo | None = None,
    runner: Runner = default_runner,
    restore_timeout: float = 3600,
    sleep: Callable[[float], None] = time.sleep,
) -> Iterator[Restored]:
    path = Path(path)
    docker_msg = "Docker is required for --from-dump; install or start Docker Desktop and retry"
    try:
        probe = runner(["docker", "version", "--format", "{{.Server.Version}}"], 30)
    except (FileNotFoundError, subprocess.TimeoutExpired):
        raise SentinelError(docker_msg) from None
    if probe.returncode != 0:
        raise SentinelError(docker_msg)

    info = info or inspect_dump(path)
    # a plain dump made with -C creates and connects to its own database; custom dumps restore into DB
    target_db = info.dbname if info.format == "plain" and info.dbname else DB
    major = pg_major or info.server_major
    if not major:
        raise SentinelError("could not read the server version from the dump; pass --pg-version N")

    name = f"sentinel-dump-{secrets.token_hex(4)}"
    pw = secrets.token_urlsafe(24)
    port = _free_port()

    def run(args: list[str], timeout: float, what: str) -> subprocess.CompletedProcess[str]:
        try:
            return runner(args, timeout)
        except subprocess.TimeoutExpired:
            raise SentinelError(
                f"{what} timed out after {int(timeout)}s; retry, or use a smaller dump"
            ) from None
        except FileNotFoundError:
            raise SentinelError(docker_msg) from None

    def exec_(*cmd: str) -> list[str]:
        return ["docker", "exec", name, *cmd]

    def fail(what: str, proc: subprocess.CompletedProcess[str]) -> SentinelError:
        detail = _tail((proc.stderr or "") or (proc.stdout or ""), pw)
        hint = (
            "; pass --pg-version N (the pg_dump client version)" if "unsupported version" in detail.lower() else ""
        )
        return SentinelError(f"{what} failed: {detail}{hint}; check the dump file and retry")

    started = False
    try:
        started = True
        proc = run(
            [
                "docker", "run", "-d", "--name", name,
                "-e", f"POSTGRES_PASSWORD={pw}",
                "-e", f"POSTGRES_DB={DB}",
                "-p", f"127.0.0.1:{port}:5432",
                f"postgres:{major}",
            ],
            300,
            "starting the Postgres container",
        )  # fmt: skip
        if proc.returncode != 0:
            raise fail("starting the Postgres container", proc)

        for attempt in range(READY_TRIES):
            ready = run(
                exec_("pg_isready", "-h", "127.0.0.1", "-U", "postgres", "-d", DB), 30, "readiness check"
            )
            if ready.returncode == 0:
                break
            if attempt < READY_TRIES - 1:
                sleep(1)
        else:
            raise SentinelError(
                "the Postgres container did not become ready within 90s; "
                "check that Docker can pull postgres:" + str(major) + " and retry"
            )

        proc = run(["docker", "cp", str(path.resolve()), f"{name}:/tmp/dump"], 3600, "copying the dump")
        if proc.returncode != 0:
            raise fail("copying the dump into the container", proc)

        if info.format == "plain":
            roles = set(info.roles)
        else:
            proc = run(exec_("pg_restore", "--schema-only", "-f", "-", "/tmp/dump"), 600, "reading dump roles")
            roles = set(roles_from_sql(proc.stdout or "")) if proc.returncode == 0 else set()
        for role in sorted(roles - {"postgres"}):
            proc = run(
                exec_("psql", "-U", "postgres", "-d", DB, "-v", "ON_ERROR_STOP=1",
                      "-c", f"CREATE ROLE {_quote_role(role)} NOLOGIN"),
                60,
                "creating roles",
            )  # fmt: skip
            if proc.returncode != 0 and "already exists" not in (proc.stderr or ""):
                raise fail("creating roles", proc)

        if info.format == "custom":
            proc = run(
                exec_("pg_restore", "--no-owner", "-U", "postgres", "-d", DB, "/tmp/dump"),
                restore_timeout,
                "restore",
            )
            m = _PG_RESTORE_ERRORS.search(proc.stderr or "")
            errors = int(m.group(1)) if m else 0
            if proc.returncode != 0 and not m:
                raise fail("restore", proc)
        else:
            proc = run(
                exec_("psql", "-q", "-U", "postgres", "-d", DB, "-v", "ON_ERROR_STOP=0", "-f", "/tmp/dump"),
                restore_timeout,
                "restore",
            )
            errors = sum(1 for ln in (proc.stderr or "").splitlines() if "ERROR:" in ln)
            if proc.returncode != 0:
                raise fail("restore", proc)
        notes = ()
        if errors:
            notes = (f"restore reported {errors} errors; some objects may be missing",)

        proc = run(exec_("psql", "-U", "postgres", "-d", target_db, "-c", "ANALYZE"), 3600, "ANALYZE")
        if proc.returncode != 0:
            raise fail("ANALYZE", proc)

        yield Restored(
            dsn=f"postgresql://postgres:{pw}@127.0.0.1:{port}/{quote(target_db, safe='')}", container=name, notes=notes, dbname=target_db
        )
    except SentinelError as exc:
        if keep:
            raise SentinelError(
                f"{exc}; the container {name} was kept (--keep); remove it with: docker rm -f {name}"
            ) from exc
        raise
    finally:
        if started:
            if keep:
                log.info("dump_container_kept", extra={"ctx": {"container": name}})
            else:
                try:
                    rm = runner(["docker", "rm", "-f", name], 60)
                    if rm.returncode != 0:
                        log.warning("dump_container_remove_failed", extra={"ctx": {"container": name}})
                except Exception:  # noqa: BLE001 - best effort, never mask the original error
                    log.warning("dump_container_remove_failed", extra={"ctx": {"container": name}})
