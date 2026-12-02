"""Reader protocol and registry: one reader per ETL tool, each producing the neutral IR."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from sentinel.etl.model import EtlJob, EtlUnit

if TYPE_CHECKING:
    from sentinel.profile.schema import Profile


class UnsafeXml(Exception):  # noqa: N818  name fixed by the interface
    """XML that declares a DOCTYPE/entities; never parsed."""


@dataclass
class ScanContext:
    """Per-scan state shared by readers: the scan root, the profile and the dbt projects found before reading."""

    root: Path
    profile: Profile
    dbt_projects: dict[str, tuple[str, ...]] = field(default_factory=dict)  # project dir (rel, "" = root) -> model paths
    cache: dict[str, Any] = field(default_factory=dict)  # readers keep per-scan data here (e.g. one dbt context per project)

    def dbt_project_of(self, rel: str) -> str | None:
        """The deepest dbt project directory containing `rel`, or None."""
        best: str | None = None
        for proj in self.dbt_projects:
            inside = proj == "" or rel.startswith(proj + "/")
            if inside and (best is None or len(proj) > len(best)):
                best = proj
        return best

    def in_dbt_models(self, rel: str) -> bool:
        proj = self.dbt_project_of(rel)
        if proj is None:
            return False
        prefix = f"{proj}/" if proj else ""
        return any(rel.startswith(f"{prefix}{mp}/") for mp in self.dbt_projects[proj])


ReadResult = EtlUnit | EtlJob | tuple[EtlUnit | EtlJob, ...] | None


class Reader(Protocol):
    """name and patterns are required. Optional: `claims(rel, ctx) -> bool` (checked before patterns) and
    `uses_context = True` (read then receives the ScanContext as `ctx`). `None` means nothing ETL-relevant."""

    name: str
    patterns: tuple[str, ...]  # lowercase globs over the file name

    def read(self, path: Path, rel: str, folder_layer: str | None) -> ReadResult: ...


READERS: dict[str, Reader] = {}


def register(reader: Reader) -> Reader:
    READERS[reader.name] = reader
    return reader
