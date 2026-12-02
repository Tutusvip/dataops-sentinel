"""SQLite persistence for audit runs, findings and per-call token accounting."""

from __future__ import annotations

import json
import sqlite3
import threading
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sentinel.errors import SentinelError
from sentinel.models import Finding, Severity, Snapshot

_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    profile_hash TEXT NOT NULL,
    database TEXT,
    target TEXT,
    status TEXT NOT NULL,
    summary_json TEXT,
    snapshot_json TEXT,
    error TEXT
);
CREATE TABLE IF NOT EXISTS findings (
    id INTEGER PRIMARY KEY,
    run_id INTEGER NOT NULL REFERENCES runs(id),
    rule_id TEXT NOT NULL,
    category TEXT NOT NULL,
    severity TEXT NOT NULL,
    severity_rank INTEGER NOT NULL,
    object_type TEXT NOT NULL,
    object_name TEXT NOT NULL,
    message TEXT NOT NULL,
    fix_sql TEXT,
    fingerprint TEXT NOT NULL,
    status TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS findings_run_idx ON findings (run_id, status, severity_rank);
CREATE TABLE IF NOT EXISTS tool_calls (
    id INTEGER PRIMARY KEY,
    session_key TEXT NOT NULL,
    tool TEXT NOT NULL,
    started_at TEXT NOT NULL,
    duration_ms REAL NOT NULL,
    response_tokens_est INTEGER NOT NULL,
    truncated INTEGER NOT NULL,
    is_error INTEGER NOT NULL
);
"""

_FINDING_COLUMNS = (
    "id, run_id, rule_id, category, severity, object_type, object_name, message, fix_sql, fingerprint, status"
)
_ORDER = "ORDER BY severity_rank, rule_id, object_name, id"


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _escape_like(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


@dataclass(frozen=True)
class StoredFinding:
    id: int
    run_id: int
    rule_id: str
    category: str
    severity: str
    object_type: str
    object_name: str
    message: str
    fix_sql: str | None
    fingerprint: str
    status: str


@dataclass(frozen=True)
class RunInfo:
    id: int
    started_at: str
    finished_at: str | None
    profile_hash: str
    database: str | None
    status: str
    summary: dict[str, Any] | None
    error: str | None
    target: str | None = None


@dataclass(frozen=True)
class RunDiff:
    run_a: int
    run_b: int
    new: list[StoredFinding]
    resolved: list[StoredFinding]
    persistent: int
    compared_categories: tuple[str, ...] | None = None  # set only when the runs audited different categories


class Store:
    def __init__(self, path: str | Path) -> None:
        target = str(path)
        try:
            if target != ":memory:":
                file_path = Path(target).expanduser()
                file_path.parent.mkdir(parents=True, exist_ok=True)
                target = str(file_path)
            self._db = sqlite3.connect(target, check_same_thread=False)
            self._db.row_factory = sqlite3.Row
            self._db.execute("PRAGMA busy_timeout = 5000")
            self._db.executescript(_SCHEMA)
            columns = [r["name"] for r in self._db.execute("PRAGMA table_info(runs)")]
            if "target" not in columns:
                self._db.execute("ALTER TABLE runs ADD COLUMN target TEXT")
                self._db.commit()
        except (OSError, sqlite3.Error) as exc:
            detail = str(exc).encode("ascii", "replace").decode()
            raise SentinelError(f"cannot open store {path}: {detail}; set store_path in sentinel.yaml") from exc
        self._lock = threading.RLock()

    def close(self) -> None:
        with self._lock:
            self._db.close()

    # runs ---------------------------------------------------------------
    def create_run(self, profile_hash: str, target: str | None = None) -> int:
        with self._lock:
            with self._db:
                cur = self._db.execute(
                    "INSERT INTO runs (started_at, profile_hash, target, status) VALUES (?, ?, ?, 'running')",
                    (_now(), profile_hash, target),
                )
            return int(cur.lastrowid)

    def complete_run(
        self,
        run_id: int,
        snapshot: Snapshot,
        summary: dict[str, Any],
        findings: list[Finding],
        accepted: list[Finding],
    ) -> None:
        with self._lock:
            rows = [self._row(run_id, f, "open") for f in findings] + [self._row(run_id, f, "accepted") for f in accepted]
            with self._db:
                self._db.executemany(
                    "INSERT INTO findings (run_id, rule_id, category, severity, severity_rank, object_type, "
                    "object_name, message, fix_sql, fingerprint, status) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    rows,
                )
                self._db.execute(
                    "UPDATE runs SET finished_at = ?, database = ?, status = 'completed', summary_json = ?, "
                    "snapshot_json = ? WHERE id = ?",
                    (_now(), snapshot.database, json.dumps(summary), snapshot.to_json(), run_id),
                )

    @staticmethod
    def _row(run_id: int, f: Finding, status: str) -> tuple[Any, ...]:
        return (
            run_id,
            f.rule_id,
            f.category.value,
            f.severity.value,
            f.severity.rank,
            f.object_type,
            f.object_name,
            f.message,
            f.fix_sql,
            f.fingerprint,
            status,
        )

    def fail_run(self, run_id: int, error: str) -> None:
        with self._lock:
            with self._db:
                self._db.execute(
                    "UPDATE runs SET finished_at = ?, status = 'failed', error = ? WHERE id = ?",
                    (_now(), error, run_id),
                )

    def get_run(self, run_id: int) -> RunInfo | None:
        with self._lock:
            row = self._db.execute(
                "SELECT id, started_at, finished_at, profile_hash, database, status, summary_json, error, target "
                "FROM runs WHERE id = ?",
                (run_id,),
            ).fetchone()
            if row is None:
                return None
            return RunInfo(
                id=row["id"],
                started_at=row["started_at"],
                finished_at=row["finished_at"],
                profile_hash=row["profile_hash"],
                database=row["database"],
                status=row["status"],
                summary=json.loads(row["summary_json"]) if row["summary_json"] else None,
                error=row["error"],
                target=row["target"],
            )

    def latest_run_id(self, target: str | None = None) -> int | None:
        with self._lock:
            if target is None:
                row = self._db.execute("SELECT max(id) FROM runs WHERE status = 'completed'").fetchone()
            else:
                row = self._db.execute(
                    "SELECT max(id) FROM runs WHERE status = 'completed' AND target = ?", (target,)
                ).fetchone()
            return row[0]

    def previous_run_id(self, run_id: int) -> int | None:
        """Newest completed run older than run_id with the same target (NULL matches NULL)."""
        with self._lock:
            row = self._db.execute(
                "SELECT max(id) FROM runs WHERE status = 'completed' AND id < ? "
                "AND target IS (SELECT target FROM runs WHERE id = ?)",
                (run_id, run_id),
            ).fetchone()
            return row[0]

    def recent_run_ids(self, target: str | None, limit: int, up_to: int | None = None) -> list[int]:
        """Newest completed runs of this target; with up_to, only ids <= up_to."""
        ceiling = up_to if up_to is not None else 2**62
        with self._lock:
            rows = self._db.execute(
                "SELECT id FROM runs WHERE status = 'completed' AND target IS ? AND id <= ? ORDER BY id DESC LIMIT ?",
                (target, ceiling, limit),
            ).fetchall()
            return [int(r[0]) for r in rows]

    def fingerprint_counts(self, run_ids: list[int]) -> Counter[str]:
        """In how many of these runs each fingerprint appears as open."""
        if not run_ids:
            return Counter()
        marks = ",".join("?" * len(run_ids))
        with self._lock:
            rows = self._db.execute(
                f"SELECT fingerprint, count(DISTINCT run_id) FROM findings "
                f"WHERE status = 'open' AND run_id IN ({marks}) GROUP BY fingerprint",
                run_ids,
            ).fetchall()
        return Counter({r[0]: int(r[1]) for r in rows})

    def diff_runs(self, run_a: int, run_b: int) -> RunDiff:
        with self._lock:
            before = self.all_findings(run_a)
            after = self.all_findings(run_b)
            cats_a, cats_b = self._categories(run_a), self._categories(run_b)
        compared: tuple[str, ...] | None = None
        if cats_a != cats_b:  # partial audits: only compare what both runs looked at (None = all categories)
            common = cats_b if cats_a is None else cats_a if cats_b is None else cats_a & cats_b
            before = [f for f in before if f.category in common]
            after = [f for f in after if f.category in common]
            compared = tuple(sorted(common))
        before_fp = {f.fingerprint for f in before}
        after_fp = {f.fingerprint for f in after}
        return RunDiff(
            run_a=run_a,
            run_b=run_b,
            new=[f for f in after if f.fingerprint not in before_fp],
            resolved=[f for f in before if f.fingerprint not in after_fp],
            persistent=len(before_fp & after_fp),
            compared_categories=compared,
        )

    def _categories(self, run_id: int) -> frozenset[str] | None:
        run = self.get_run(run_id)
        cats = run.summary.get("categories") if run and run.summary else None
        return frozenset(cats) if isinstance(cats, list) else None

    def get_snapshot(self, run_id: int) -> Snapshot | None:
        with self._lock:
            row = self._db.execute("SELECT snapshot_json FROM runs WHERE id = ?", (run_id,)).fetchone()
            if row is None or row[0] is None:
                return None
            return Snapshot.from_json(row[0])

    # findings -----------------------------------------------------------
    def query_findings(
        self,
        run_id: int,
        *,
        status: str = "open",
        min_severity: Severity | None = None,
        category: str | None = None,
        object_like: str | None = None,
        object_exact: str | None = None,
        offset: int = 0,
        limit: int = 20,
    ) -> tuple[list[StoredFinding], int]:
        with self._lock:
            where = ["run_id = ?", "status = ?"]
            params: list[Any] = [run_id, status]
            if min_severity is not None:
                where.append("severity_rank <= ?")
                params.append(min_severity.rank)
            if category:
                where.append("category = ?")
                params.append(category)
            if object_like:
                where.append("object_name LIKE ? ESCAPE '\\'")
                params.append(f"%{_escape_like(object_like)}%")
            if object_exact:
                esc = _escape_like(object_exact)
                where.append(
                    "(object_name = ? OR object_name LIKE ? ESCAPE '\\' OR object_name LIKE ? ESCAPE '\\' "
                    "OR object_name LIKE ? ESCAPE '\\')"
                )
                params.extend([object_exact, f"{esc}.%", f"{esc}->%", f"%->{esc}"])
            clause = " AND ".join(where)
            total = self._db.execute(f"SELECT count(*) FROM findings WHERE {clause}", params).fetchone()[0]
            rows = self._db.execute(
                f"SELECT {_FINDING_COLUMNS} FROM findings WHERE {clause} {_ORDER} LIMIT ? OFFSET ?",
                [*params, limit, offset],
            ).fetchall()
            return [StoredFinding(**dict(r)) for r in rows], int(total)

    def all_findings(self, run_id: int, status: str = "open") -> list[StoredFinding]:
        with self._lock:
            rows = self._db.execute(
                f"SELECT {_FINDING_COLUMNS} FROM findings WHERE run_id = ? AND status = ? {_ORDER}",
                (run_id, status),
            ).fetchall()
            return [StoredFinding(**dict(r)) for r in rows]

    def get_finding(self, finding_id: int) -> StoredFinding | None:
        with self._lock:
            row = self._db.execute(f"SELECT {_FINDING_COLUMNS} FROM findings WHERE id = ?", (finding_id,)).fetchone()
            return StoredFinding(**dict(row)) if row else None

    # tool calls ---------------------------------------------------------
    def log_tool_call(
        self,
        session_key: str,
        tool: str,
        duration_ms: float,
        response_tokens_est: int,
        truncated: bool,
        is_error: bool,
    ) -> None:
        with self._lock:
            with self._db:
                self._db.execute(
                    "INSERT INTO tool_calls (session_key, tool, started_at, duration_ms, response_tokens_est, "
                    "truncated, is_error) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (session_key, tool, _now(), duration_ms, response_tokens_est, int(truncated), int(is_error)),
                )

    def count_tool_calls(self) -> int:
        with self._lock:
            return int(self._db.execute("SELECT count(*) FROM tool_calls").fetchone()[0])
