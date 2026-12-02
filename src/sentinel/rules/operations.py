"""OPS_* rules: table maintenance and query performance."""

from __future__ import annotations

from collections.abc import Iterator

from sentinel.models import Category, Severity, Snapshot
from sentinel.profile.schema import Profile
from sentinel.rules.base import Hit, qn, rule


@rule(
    "OPS_TABLE_BLOAT",
    Category.OPS,
    Severity.LOW,
    "Dead tuples bloat table and indexes; vacuum reclaims space and improves seq scan speed.",
)
def table_bloat(snap: Snapshot, profile: Profile) -> Iterator[Hit]:
    for stats in snap.table_stats:
        dead = stats.dead_tuples
        live = stats.live_tuples
        total = live + dead

        # Check if dead tuples exceed threshold
        if total == 0:
            continue

        if dead >= profile.operations.min_dead_tuples and dead / total >= profile.operations.dead_tuple_ratio:
            pct = 100 * dead / total if total > 0 else 0
            # Parse fqn to get schema and name
            parts = stats.table_fqn.split(".", 1)
            if len(parts) == 2:
                schema, name = parts
            else:
                schema = "public"
                name = stats.table_fqn

            qname = qn(schema, name)
            message = f"{dead} dead tuples ({pct:.0f}% of rows)"
            fix_sql = f"VACUUM (ANALYZE) {qname};"
            yield Hit("table", stats.table_fqn, message, fix_sql)


@rule(
    "OPS_STALE_STATS",
    Category.OPS,
    Severity.LOW,
    "Stale statistics cause planner to choose slow plans; analyze after bulk loads.",
)
def stale_stats(snap: Snapshot, profile: Profile) -> Iterator[Hit]:
    for stats in snap.table_stats:
        live = stats.live_tuples
        mods = stats.mods_since_analyze
        last_analyze = stats.last_analyze

        # Never analyzed, with at least min_dead_tuples rows (the row floor shared by both OPS rules)
        if last_analyze is None and live >= profile.operations.min_dead_tuples:
            parts = stats.table_fqn.split(".", 1)
            if len(parts) == 2:
                schema, name = parts
            else:
                schema = "public"
                name = stats.table_fqn

            qname = qn(schema, name)
            yield Hit("table", stats.table_fqn, "never analyzed", f"ANALYZE {qname};")
        # Stale stats based on modifications
        elif mods >= profile.operations.min_dead_tuples and mods / max(live, 1) >= profile.operations.stale_stats_mod_ratio:
            parts = stats.table_fqn.split(".", 1)
            if len(parts) == 2:
                schema, name = parts
            else:
                schema = "public"
                name = stats.table_fqn

            qname = qn(schema, name)
            message = f"{mods} rows modified since last analyze"
            yield Hit("table", stats.table_fqn, message, f"ANALYZE {qname};")
