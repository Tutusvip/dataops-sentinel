"""Apply an organize plan: backup, exact byte-preserving edits, renames, moves, verification, rollback."""

from __future__ import annotations

import os
import posixpath
import re
import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from xml.sax.saxutils import escape as xml_escape

from sentinel.errors import SentinelError
from sentinel.etl.model import EtlProject
from sentinel.etl.organize.plan import (
    PlanItem,
    RenamePlan,
    basename_swap,
    build_plan,
    decode_xml,
    entry_filename_spans,
    unescape_text,
)
from sentinel.etl.scan import scan
from sentinel.profile.schema import Profile

PLAN_CHANGED = "plan changed since it was shown; run sentinel etl organize again and review it"
_STEP_TAGS = "name|from|to|source_step|target_step|send_true_to|send_false_to"
_QUOTES = {'"': "&quot;", "'": "&apos;"}
TMP_SUFFIX = ".sentinel-tmp"


@dataclass(frozen=True)
class ApplyResult:
    backup: Path
    results: tuple[tuple[PlanItem, str], ...]


def _esc_new(text: str) -> str:
    return xml_escape(text, _QUOTES)


def _read_xml(path: Path) -> tuple[bytes, str, str, bytes]:
    """(original bytes, text, codec, bom) - codec is a concrete python codec so re-encoding matches the original."""
    data = path.read_bytes()
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        bom = data[:2]
        return data, data[2:].decode("utf-16-le" if bom == b"\xff\xfe" else "utf-16-be"), "utf-16-le" if bom == b"\xff\xfe" else "utf-16-be", bom
    text, codec, had_bom = decode_xml(data)
    return data, text, codec, b"\xef\xbb\xbf" if had_bom else b""


def _encode(text: str, codec: str, bom: bytes) -> bytes:
    return bom + text.encode(codec, errors="xmlcharrefreplace")


class _Journal:
    """Undo actions, reversed on failure."""

    def __init__(self) -> None:
        self._undo: list[Callable[[], None]] = []

    def write_bytes(self, path: Path, new: bytes) -> None:
        original = path.read_bytes()
        self._undo.append(lambda: path.write_bytes(original))
        path.write_bytes(new)

    def rename(self, src: Path, dst: Path) -> None:
        os.rename(src, dst)
        self._undo.append(lambda: os.rename(dst, src))

    def move(self, src: Path, dst: Path) -> None:
        """Move a folder with a single os.rename: it either moves whole or not at all (never copy-and-delete)."""
        missing = [p for p in reversed(dst.parents) if not p.exists()]
        try:
            dst.parent.mkdir(parents=True, exist_ok=True)
            if dst.exists():
                raise FileExistsError(17, "target exists")
            os.rename(src, dst)
        except OSError as exc:
            for made in reversed(missing):
                try:
                    made.rmdir()
                except OSError:
                    pass
            reason = exc.strerror or type(exc).__name__
            raise SentinelError(f"could not move {src.name} ({reason}); close Spoon or files in it, or move it by hand") from exc
        for made in missing:
            self._undo.append(lambda made=made: made.rmdir())
        self._undo.append(lambda: os.rename(dst, src))

    def rollback(self) -> list[str]:
        problems: list[str] = []
        for undo in reversed(self._undo):
            try:
                undo()
            except Exception as exc:  # keep reversing the rest
                problems.append(f"{type(exc).__name__}")
        self._undo.clear()
        return problems


def _make_backup(root: Path, now: datetime) -> Path:
    zip_path = root.parent / f"{root.name}_sentinel_backup_{now:%Y%m%d-%H%M%S}.zip"
    if zip_path.exists():
        raise SentinelError(f"backup {zip_path.name} already exists; wait a second or move it away, then run again")
    files = sorted(p for p in root.rglob("*") if p.is_file())
    try:
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
            for f in files:
                zf.write(f, f.relative_to(root).as_posix())
        with zipfile.ZipFile(zip_path) as zf:
            if zf.testzip() is not None or len(zf.namelist()) != len(files):
                raise SentinelError("backup zip failed verification; nothing was changed")
    except BaseException:
        zip_path.unlink(missing_ok=True)
        raise
    return zip_path


def _broken(project: EtlProject) -> set[tuple[str, str]]:
    return {
        (j.path, e.name)
        for j in project.jobs
        for e in j.entries
        if e.type in ("job", "transformation") and e.resolved_path is None
    }


def _edit_steps(journal: _Journal, root: Path, items: list[PlanItem]) -> None:
    by_file: dict[str, list[PlanItem]] = {}
    for item in items:
        by_file.setdefault(item.path, []).append(item)
    for rel, group in sorted(by_file.items()):
        path = root / rel
        data, text, codec, bom = _read_xml(path)
        for item in group:
            pattern = re.compile(rf"<({_STEP_TAGS})>{re.escape(xml_escape(item.old))}</\1>")
            text, n = pattern.subn(lambda m, item=item: f"<{m.group(1)}>{_esc_new(item.new)}</{m.group(1)}>", text)
            if n != item.count:
                raise SentinelError(f"step '{item.old}' in {rel}: {n} replacement(s), expected {item.count}")
        journal.write_bytes(path, _encode(text, codec, bom))


def _edit_filenames(journal: _Journal, root: Path, items: list[PlanItem]) -> None:
    """Rewrite exactly the planned job-entry <filename> values, located by entry position, nothing else."""
    by_job: dict[str, dict[int, tuple[str, str]]] = {}
    for item in items:
        if len(item.edits) != item.count:
            raise SentinelError(f"{item.path}: {len(item.edits)} reference edit(s), expected {item.count}")
        for job_path, index, old, new in item.edits:
            entries = by_job.setdefault(job_path, {})
            if index in entries:
                raise SentinelError(f"entry {index + 1} of {job_path} is edited twice")
            entries[index] = (old, new)
    for rel, edits in sorted(by_job.items()):
        path = root / rel
        data, text, codec, bom = _read_xml(path)
        spans = entry_filename_spans(text)
        for index in sorted(edits, reverse=True):  # back to front keeps earlier offsets valid
            old, new = edits[index]
            span = spans[index] if spans is not None and index < len(spans) else None
            if span is None or unescape_text(span[2]) != old:
                raise SentinelError(f"entry {index + 1} of {rel} no longer holds '{old}'")
            text = text[: span[0]] + _esc_new(new) + text[span[1] :]
        journal.write_bytes(path, _encode(text, codec, bom))


def _rename_file(journal: _Journal, src: Path, dst: Path) -> None:
    if src.name.lower() == dst.name.lower():  # case-only: go through a temporary name
        if dst.exists() and not os.path.samefile(src, dst):
            raise SentinelError(f"{dst.name} already exists")
        tmp = src.with_name(src.name + TMP_SUFFIX)
        if tmp.exists():
            raise SentinelError(f"{tmp.name} already exists; remove it and run again")
        journal.rename(src, tmp)
        if dst.exists():
            raise SentinelError(f"{dst.name} already exists")
        journal.rename(tmp, dst)
        return
    if dst.exists():
        raise SentinelError(f"{dst.name} already exists")
    journal.rename(src, dst)


def _verify(root: Path, profile: Profile, before: EtlProject, path_map: dict[str, str], applied: list[PlanItem]) -> None:
    project = scan(root, profile)
    mapped_before = {(path_map.get(p, p), e) for p, e in _broken(before)}
    new_broken = _broken(project) - mapped_before
    if new_broken:
        raise SentinelError(f"{len(new_broken)} new ETL_BROKEN_REFERENCE hit(s), e.g. {sorted(new_broken)[0][0]}")
    for job in before.jobs:  # every entry still points at the same file (or its renamed path), entry by entry
        after = project.job(path_map.get(job.path, job.path))
        if after is None or len(after.entries) != len(job.entries):
            raise SentinelError(f"job {job.path} lost or gained entries")
        for index, (old, new) in enumerate(zip(job.entries, after.entries)):
            if old.resolved_path is not None and new.resolved_path != path_map.get(old.resolved_path, old.resolved_path):
                raise SentinelError(f"entry {index + 1} of {after.path} now points at another file")
    units = {u.path: {s.name for s in u.steps} for u in project.units}
    for item in applied:
        for job_path, index, _old, target in item.edits:
            job = project.job(path_map.get(job_path, job_path))
            if job is None or job.entries[index].target != target:
                raise SentinelError(f"entry {index + 1} of {job_path} was not rewritten")
        if item.kind == "step":
            path = path_map.get(item.path, item.path)
            if item.new not in units.get(path, set()):
                raise SentinelError(f"step '{item.new}' missing from {path}")
        elif item.kind == "file":
            parent = (root / item.path).parent
            names = os.listdir(parent)
            if item.new not in names or item.old in names:
                raise SentinelError(f"file {item.old} was not renamed to {item.new}")
            renamed = path_map[item.path]
            for job in project.jobs:
                for e in job.entries:
                    if e.resolved_path == renamed and basename_swap(e.target, item.new) != e.target:
                        raise SentinelError(f"{job.path} still refers to {item.old}")
        elif item.kind == "move":
            if not Path(item.new).exists() or (root / item.path).exists():
                raise SentinelError(f"folder {item.path} was not moved")


def apply_plan(
    root: Path,
    plan: RenamePlan,
    expected_hash: str,
    profile: Profile,
    *,
    relative_paths: bool = False,
    now: datetime | None = None,
) -> ApplyResult:
    fresh = build_plan(root, profile, relative_paths=relative_paths)
    if fresh.hash != expected_hash:
        raise SentinelError(PLAN_CHANGED)
    safe = [i for i in fresh.items if i.safe]
    results = tuple((i, "applied" if i.safe else f"skipped: {i.skip_reason}") for i in fresh.items)
    backup = _make_backup(root, now or datetime.now())
    before = scan(root, profile)
    files = [i for i in safe if i.kind == "file"]
    path_map = {i.path: posixpath.join(posixpath.dirname(i.path), i.new) for i in files}

    journal = _Journal()
    try:
        _edit_steps(journal, root, [i for i in safe if i.kind == "step"])
        _edit_filenames(journal, root, [i for i in safe if i.kind in ("file", "path")])
        for item in files:
            _rename_file(journal, root / item.path, root / path_map[item.path])
        for item in (i for i in safe if i.kind == "move"):
            journal.move(root / item.path, Path(item.new))
        _verify(root, profile, before, path_map, safe)
    except BaseException as exc:
        problems = journal.rollback()
        if not isinstance(exc, Exception):
            raise
        cause = str(exc) if isinstance(exc, SentinelError) else type(exc).__name__
        cause = cause.encode("ascii", "replace").decode()
        extra = f"; rollback problems: {', '.join(problems)}" if problems else ""
        raise SentinelError(f"organize failed and was rolled back ({cause}){extra}; backup: {backup}") from exc
    return ApplyResult(backup, results)
