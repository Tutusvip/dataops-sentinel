"""Idempotent sync of issue drafts to a tracker: comment on the open issue by label, else create."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from sentinel.issues.consolidate import IssueDraft
from sentinel.issues.trackers import IssueTracker


@dataclass(frozen=True)
class SyncResult:
    action: str
    key: str | None
    label: str
    title: str


def sync_issues(
    drafts: list[IssueDraft],
    tracker: IssueTracker | None,
    *,
    apply: bool,
    run_id: int,
    database: str,
    on_result: Callable[[SyncResult], None] | None = None,
) -> list[SyncResult]:
    if not apply or tracker is None:
        results = [SyncResult("would-sync", None, d.label, d.title) for d in drafts]
        for r in results:
            if on_result:
                on_result(r)
        return results
    results = []
    for d in drafts:
        existing = tracker.find_open(d.label)
        if existing:
            text = f"Sentinel run {run_id} on {database}: {d.object_count} object(s) still violate {d.rule_id}."
            tracker.comment(existing, text)
            result = SyncResult("commented", existing, d.label, d.title)
        else:
            result = SyncResult("created", tracker.create(d), d.label, d.title)
        results.append(result)
        if on_result:
            on_result(result)
    return results
