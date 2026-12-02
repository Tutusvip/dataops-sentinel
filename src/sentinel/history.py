"""Run-pair resolution shared by the compare_runs MCP tool and `sentinel diff`."""

from __future__ import annotations

from typing import Literal

from sentinel.errors import SentinelError
from sentinel.store import RunInfo, Store


def resolve_pair(
    store: Store, target: str | None, run_a: int, run_b: int, surface: Literal["mcp", "cli"] = "mcp"
) -> tuple[int, int]:
    """Return (older, newer) completed run ids; 0 means latest (b) or the run before b (a)."""

    def completed(run_id: int) -> RunInfo:
        run = store.get_run(run_id)
        if run is None or run.status != "completed":
            raise SentinelError(f"run {run_id} not found or not completed")
        if target is not None and run.target is not None and run.target != target:
            raise SentinelError(f"run {run_id} belongs to a different database")
        return run

    if run_b > 0:
        b = completed(run_b)
    else:
        latest = store.latest_run_id(target)
        if latest is None:
            raise SentinelError(
                "No completed audit yet. Run sentinel audit first."
                if surface == "cli"
                else "No completed audit yet. Call run_audit first."
            )
        b = completed(latest)
    if run_a > 0:
        a = completed(run_a)
    else:
        previous = store.previous_run_id(b.id)
        if previous is None:
            again = "sentinel audit" if surface == "cli" else "run_audit"
            raise SentinelError(f"only one audit of this database so far; run {again} again later to compare")
        a = completed(previous)
    if a.target is not None and b.target is not None and a.target != b.target:
        raise SentinelError(f"runs {a.id} and {b.id} belong to different databases")
    if a.id == b.id:
        raise SentinelError("pick two different runs")
    if a.id > b.id:
        raise SentinelError("run_a must be older than run_b")
    return a.id, b.id
