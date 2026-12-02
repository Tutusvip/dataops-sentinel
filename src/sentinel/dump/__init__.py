"""Audit a pg_dump backup via a throwaway local restore."""

from __future__ import annotations

import hashlib
from pathlib import Path

from sentinel.dump.inspect import DumpInfo
from sentinel.profile.schema import Profile, RuleConfig

STATS_RULES = ("STR_UNUSED_INDEX", "OPS_TABLE_BLOAT", "OPS_STALE_STATS", "QRY_TOP_COST")
RESTORED_NOTE = f"restored copy: usage statistics unavailable ({', '.join(STATS_RULES)} skipped)"


def restored_profile(profile: Profile) -> Profile:
    """Copy of the profile with the usage-statistics rules disabled (a restored copy has no statistics)."""
    rules = dict(profile.rules)
    for rule_id in STATS_RULES:
        current = rules.get(rule_id)
        rules[rule_id] = RuleConfig(enabled=False, severity=current.severity if current else None)
    return profile.model_copy(update={"rules": rules})


def dump_target(info: DumpInfo, path: Path, name: str | None = None) -> str:
    """Stable identity of the dumped database, so successive dumps can be compared with `sentinel diff`."""
    return hashlib.sha256(("dump:" + (name or info.dbname or path.stem)).lower().encode()).hexdigest()[:16]


NO_NAME_NOTE = "dump has no database name; history keyed by file name - pass --name to compare runs across files"
