"""ETL layer: scan ETL projects and attach them to a snapshot (imports are lazy to avoid a cycle with sentinel.models)."""

from __future__ import annotations

import hashlib
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from sentinel.models import Snapshot
    from sentinel.profile.schema import Profile

_ETL_ONLY_NOTE = "ETL-only audit: database cross-checks skipped (ETL_TARGET_MISSING, ETL_UNLOADED_TABLE, ETL_TARGET_REQUIRED_COLUMN)"


def attach_etl(snap: Snapshot, profile: Profile, root: Path | None = None) -> Snapshot:
    from sentinel.etl.scan import scan
    from sentinel.models import QuerySource

    if snap.etl is not None:
        return snap
    folder = root if root is not None else (Path(profile.etl.root) if profile.etl.root else None)
    if folder is None:
        return snap
    project = scan(folder, profile)
    extra = tuple(
        QuerySource(kind="etl", name=f"etl:{unit.path}#{st.origin}", sql=st.sql)
        for unit in project.units
        for st in unit.statements
    )
    return replace(snap, etl=project, queries=snap.queries + extra, notes=snap.notes + project.notes)


def etl_only_snapshot(root: Path, profile: Profile) -> Snapshot:
    from sentinel.models import Snapshot

    s = attach_etl(Snapshot(database=f"etl:{root.name}"), profile, root)
    return replace(s, notes=(_ETL_ONLY_NOTE,) + s.notes)


def etl_target(root: Path) -> str:
    return hashlib.sha256(("etl:" + str(root.resolve()).lower()).encode()).hexdigest()[:16]
