"""ASCII text views of an organize plan (shared by the CLI and the read-only MCP view)."""

from __future__ import annotations

from collections import Counter

from sentinel.budget import cell
from sentinel.etl.organize.plan import PlanItem, RenamePlan


def ascii_safe(text: str) -> str:
    return text.encode("ascii", "replace").decode("ascii")


def status_of(item: PlanItem) -> str:
    return "planned" if item.safe else f"unsafe: {item.skip_reason}"


def result_row(item: PlanItem, status: str, width: int = 80) -> str:
    return "|".join(ascii_safe(cell(v, width)) for v in (item.kind, item.path, item.old, item.new, status))


def plan_rows(items: tuple[PlanItem, ...], cap: int, width: int = 80) -> list[str]:
    rows = [result_row(i, status_of(i), width) for i in items[:cap]]
    if len(items) > cap:
        rows.append(f"... and {len(items) - cap} more")
    return rows


def plan_counts(plan: RenamePlan) -> str:
    safe = sum(1 for i in plan.items if i.safe)
    kinds = Counter(i.kind for i in plan.items)
    by_kind = ", ".join(f"{k}={kinds[k]}" for k in sorted(kinds)) or "none"
    return f"{len(plan.items)} items: {safe} planned, {len(plan.items) - safe} unsafe ({by_kind})"


def format_plan(plan: RenamePlan, cap: int, width: int = 80) -> str:
    lines = ["kind|path|old|new|status", *plan_rows(plan.items, cap, width), plan_counts(plan), f"plan hash: {plan.hash}"]
    return "\n".join(lines)
