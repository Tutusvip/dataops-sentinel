"""Walk an ETL folder, dispatch files to readers and resolve job-to-file references."""

from __future__ import annotations

import dataclasses
import fnmatch
import posixpath
import xml.etree.ElementTree as ET
from pathlib import Path

import yaml

from sentinel.errors import SentinelError
from sentinel.etl.model import EtlFile, EtlJob, EtlProject, EtlUnit
from sentinel.etl.readers import dbt, pentaho, python, sql_scripts  # noqa: F401  registers the readers
from sentinel.etl.readers.base import READERS, Reader, ScanContext, UnsafeXml
from sentinel.profile.schema import Profile

MAX_BYTES = 50 * 1024 * 1024
_DIR_VARS = ("${Internal.Entry.Current.Directory}", "${Internal.Job.Filename.Directory}")


_ALWAYS_SKIP = frozenset({".venv", "venv", "site-packages", "__pycache__", ".git"})
_DBT_SKIP = frozenset({"target", "dbt_packages", "logs"})
DBT_PROJECT_FILE = "dbt_project.yml"


def _reader_for(rel: str, ctx: ScanContext) -> Reader | None:
    """Readers that claim the file win; otherwise the first reader whose pattern matches the file name."""
    for r in READERS.values():
        claims = getattr(r, "claims", None)
        if claims is not None and claims(rel, ctx):
            return r
    lower = rel.rsplit("/", 1)[-1].lower()
    return next((r for r in READERS.values() if any(fnmatch.fnmatchcase(lower, p) for p in r.patterns)), None)


def _builtin_skip(rel: str, dbt_dirs: tuple[str, ...] = ()) -> bool:
    parts = rel.split("/")[:-1]
    if any(p.lower() in _ALWAYS_SKIP for p in parts):
        return True
    for proj in dbt_dirs:
        prefix = f"{proj}/" if proj else ""
        if rel.startswith(prefix) and rel[len(prefix) :].split("/")[0].lower() in _DBT_SKIP and "/" in rel[len(prefix) :]:
            return True
    return False


def _model_paths(path: Path, notes: list[str] | None = None, rel: str = "") -> tuple[str, ...]:
    """`model-paths` of a dbt_project.yml (default ["models"]); unreadable or odd values fall back to the default."""
    default = ("models",)
    try:
        if path.stat().st_size > MAX_BYTES:
            return default
        data = yaml.safe_load(path.read_text(encoding="utf-8-sig", errors="replace"))
    except (RecursionError, MemoryError):
        if notes is not None:
            notes.append(f"{rel} yaml nested too deeply; default model paths used")
        return default
    except (OSError, yaml.YAMLError):
        return default
    raw = data.get("model-paths", data.get("source-paths")) if isinstance(data, dict) else None
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list):
        return default
    cleaned = tuple(p.strip().replace("\\", "/").removeprefix("./").strip("/") for p in raw if isinstance(p, str) and p.strip())
    return cleaned or default


def _excluded(rel: str, pattern: str) -> bool:
    rel, pattern = rel.lower(), pattern.lower()
    if fnmatch.fnmatchcase(rel, pattern):
        return True
    return pattern.startswith("**/") and fnmatch.fnmatchcase(rel, pattern[3:])


def _folder_layer(rel: str, profile: Profile) -> str | None:
    mapping = {k.lower(): v for k, v in profile.etl.folder_layers.items()}
    layers = {layer.name for layer in profile.layers}
    folders = [f.lower() for f in reversed(rel.split("/")[:-1])]
    for key in folders:
        if key in mapping:
            return mapping[key]
    return next((key for key in folders if key in layers), None)


def _index(known_paths: set[str]) -> dict[str, list[str]]:
    index: dict[str, list[str]] = {}
    for p in sorted(known_paths):
        index.setdefault(p.lower(), []).append(p)
    return index


def _is_absolute(path: str) -> bool:
    return path.startswith(("/", "file:")) or (len(path) > 1 and path[1] == ":") or "${" in path


def _resolve(
    target: str, job_path: str, known_paths: set[str], index: dict[str, list[str]] | None = None
) -> str | None:
    if not target:
        return None
    index = index if index is not None else _index(known_paths)
    folder = posixpath.dirname(job_path) or "."
    path = target
    for var in _DIR_VARS:
        path = path.replace(var, folder)
    path = path.replace("\\", "/")
    if not _is_absolute(path):
        beside = posixpath.normpath(posixpath.join(posixpath.dirname(job_path), path))
        if beside in known_paths:
            return beside
        norm = posixpath.normpath(path)
        if norm == ".." or norm.startswith("../"):
            return None
        if norm in known_paths:
            return norm
        hit = index.get(norm.lower(), [])
        return hit[0] if len(hit) == 1 else None
    segments = [s for s in posixpath.normpath(path).split("/") if s and s not in (".", "..") and not s.endswith(":")]
    for start in range(len(segments)):
        hit = index.get("/".join(segments[start:]).lower(), [])
        if hit:
            return hit[0] if len(hit) == 1 else None  # several case-variants: ambiguous
    return None


def scan(root: Path, profile: Profile) -> EtlProject:
    if not root.is_dir():
        raise SentinelError(f"ETL folder not found: {root}; check etl.root in sentinel.yaml or the FOLDER argument")
    patterns = profile.etl.obsolete_dir_patterns
    files: list[EtlFile] = []
    units: list[EtlUnit] = []
    jobs: list[EtlJob] = []
    notes: list[str] = []
    try:
        candidates = sorted((p.relative_to(root).as_posix(), p) for p in root.rglob("*") if p.is_file())
    except OSError as e:
        raise SentinelError(f"cannot read the ETL folder {root} ({type(e).__name__}); check permissions or exclude the folder in etl.exclude") from e
    ctx = ScanContext(root, profile)
    active: list[tuple[str, Path, bool]] = []
    for rel, path in candidates:
        if _builtin_skip(rel) or any(_excluded(rel, pat) for pat in profile.etl.exclude):
            continue
        folders = [f.lower() for f in rel.split("/")[:-1]]
        obsolete = any(p.lower() in f for f in folders for p in patterns)
        active.append((rel, path, obsolete))
        if not obsolete and rel.rsplit("/", 1)[-1] == DBT_PROJECT_FILE:
            ctx.dbt_projects[rel.rpartition("/")[0]] = _model_paths(path, notes, rel)
    dbt_dirs = tuple(ctx.dbt_projects)
    for rel, path, obsolete in active:
        if dbt_dirs and _builtin_skip(rel, dbt_dirs):
            continue
        try:
            size = path.stat().st_size
        except OSError:
            size = 0
        reader = _reader_for(rel, ctx)
        files.append(EtlFile(rel, size, obsolete, reader.name if reader else None))
        if obsolete or reader is None:
            continue
        if size > MAX_BYTES:
            notes.append(f"{rel} skipped (too large)")
            continue
        try:
            if getattr(reader, "uses_context", False):
                result = reader.read(path, rel, _folder_layer(rel, profile), ctx=ctx)  # type: ignore[call-arg]
            else:
                result = reader.read(path, rel, _folder_layer(rel, profile))
        except (UnsafeXml, ET.ParseError, yaml.YAMLError, OSError, ValueError, LookupError, RecursionError, MemoryError) as e:
            notes.append(f"{rel} skipped ({type(e).__name__})")
            continue
        for item in () if result is None else (result if isinstance(result, tuple) else (result,)):
            if isinstance(item, EtlJob):
                jobs.append(item)
            else:
                units.append(item)
                notes.extend(f"{rel} {n}" for n in item.notes)
    known = {f.path for f in files}
    index = _index(known)
    resolved = [
        dataclasses.replace(
            j,
            entries=tuple(dataclasses.replace(e, resolved_path=_resolve(e.target, j.path, known, index)) for e in j.entries),
        )
        for j in jobs
    ]
    return EtlProject(str(root), tuple(units), tuple(resolved), tuple(files), tuple(notes))
