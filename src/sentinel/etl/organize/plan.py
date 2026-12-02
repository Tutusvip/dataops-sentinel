"""Deterministic organize plan: step renames, file casing, job paths and obsolete folders. Pure: reads only."""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import posixpath
import re
from collections import Counter
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from xml.sax.saxutils import escape as xml_escape
from xml.sax.saxutils import unescape as xml_unescape

from sentinel.errors import SentinelError
from sentinel.etl.model import EtlJob, EtlProject, EtlUnit
from sentinel.etl.scan import scan
from sentinel.profile.schema import Profile
from sentinel.rules.etl import is_absolute_target, is_generic_step, suggest_step_name

UNSAFE_OTHER_FIELDS = "name also used in other step fields"
UNSAFE_PATTERN = "does not match etl.file_name_pattern; rename by hand"
UNSAFE_OUTSIDE = "target outside the ETL folder"
UNSAFE_NO_ARCHIVE = "set etl.archive_dir to move obsolete folders"
UNSAFE_NOT_FILENAME = "job entry reference is not a <filename> element"
UNSAFE_UNLOCATED = "job entries cannot be located unambiguously; edit the job by hand"
UNSAFE_OTHER_FILE = "referenced from another file"
UNSAFE_OTHER_DRIVE = "etl.archive_dir is on another drive; move obsolete folders by hand"
RELATIVE_DIR_VAR = "${Internal.Entry.Current.Directory}"
_FILE_EXTENSIONS = (".ktr", ".kjb", ".sql")
_XML_EXTENSIONS = (".ktr", ".kjb")
_ENTITIES = {"&quot;": '"', "&apos;": "'"}
_ENTRY_OPEN = re.compile(r"<entry[\s>/]")
_ENTRY_RE = re.compile(r"<entry>(.*?)</entry>", re.S)
_FILENAME_RE = re.compile(r"<filename>(.*?)</filename>", re.S)
_PROLOG_ENCODING = re.compile(rb"""^\s*<\?xml[^>]*encoding\s*=\s*["']([A-Za-z0-9._-]+)["']""")

EntryEdit = tuple[str, int, str, str]  # (job path, entry index in document order, original target, new target)


@dataclass(frozen=True)
class PlanItem:
    kind: Literal["step", "file", "path", "move"]
    path: str  # posix, relative to the root
    old: str
    new: str
    reason: str
    references: tuple[str, ...]
    safe: bool
    skip_reason: str = ""
    count: int = 0  # exact number of replacements apply must make
    edits: tuple[EntryEdit, ...] = ()  # the job-entry <filename> elements this item rewrites


@dataclass(frozen=True)
class RenamePlan:
    root: str
    items: tuple[PlanItem, ...]

    @property
    def hash(self) -> str:
        ordered = sorted(self.items, key=lambda i: (i.path, i.kind, i.old))
        canon = json.dumps([dataclasses.asdict(i) for i in ordered], sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        return hashlib.sha256(canon.encode("ascii")).hexdigest()[:12]


def decode_xml(data: bytes) -> tuple[str, str, bool]:
    """Return (text, python codec, had_bom) honoring a BOM or the prolog encoding (default utf-8)."""
    if data.startswith(b"\xef\xbb\xbf"):
        return data[3:].decode("utf-8"), "utf-8", True
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16"), "utf-16", False
    m = _PROLOG_ENCODING.match(data)
    codec = m.group(1).decode("ascii") if m else "utf-8"
    return data.decode(codec), codec, False


def unescape_text(raw: str) -> str:
    return xml_unescape(raw, _ENTITIES)


def entry_filename_spans(text: str) -> list[tuple[int, int, str] | None] | None:
    """Per job entry (document order): (start, end, raw value) of its single <filename> element, or None when it has
    not exactly one; None overall when the <entry> elements cannot be delimited unambiguously in the raw text."""
    matches = list(_ENTRY_RE.finditer(text))
    if len(matches) != len(_ENTRY_OPEN.findall(text)):
        return None
    spans: list[tuple[int, int, str] | None] = []
    for m in matches:
        found = list(_FILENAME_RE.finditer(text, m.start(1), m.end(1)))
        if len(found) != 1:
            spans.append(None)
            continue
        raw = found[0].group(1)
        start = found[0].start(1) + len(raw) - len(raw.lstrip())
        end = found[0].end(1) - (len(raw) - len(raw.rstrip()))
        spans.append((start, end, text[start:end]))
    return spans


def _decode_any(data: bytes) -> str:
    try:
        return decode_xml(data)[0]
    except (UnicodeDecodeError, LookupError):
        return data.decode("latin-1")


class _Texts:
    """Raw text of every active (non-obsolete) .ktr/.kjb file, for reference searches."""

    def __init__(self, root: Path, project: EtlProject) -> None:
        self.text: dict[str, str] = {}
        for f in project.files:
            if not f.obsolete and f.path.lower().endswith(_XML_EXTENSIONS):
                try:
                    self.text[f.path] = _decode_any((root / f.path).read_bytes())
                except OSError:
                    self.text[f.path] = ""
        self.lower = {k: v.lower() for k, v in self.text.items()}
        self.slashed = {k: v.replace("\\", "/") for k, v in self.lower.items()}

    def mention_count(self, path: str, needle: str) -> int:
        """Case-insensitive occurrences of a file name (raw or XML-escaped) in one file."""
        low, esc = needle.lower(), xml_escape(needle).lower()
        text = self.lower[path]
        return text.count(low) + (text.count(esc) if esc != low else 0)


def _step_reference_counts(root: ET.Element, old: str) -> tuple[int, int, int]:
    """(step <name> matches, hop endpoints, error-handling/send-to references) for an exact step name."""
    names = sum(1 for s in root.findall("step") if (s.findtext("name") or "") == old)
    hops = sum(1 for h in root.findall("order/hop") for tag in ("from", "to") if (h.findtext(tag) or "") == old)
    errors = sum(1 for e in root.findall("step_error_handling/error") for tag in ("source_step", "target_step") if (e.findtext(tag) or "") == old)
    errors += sum(1 for tag in ("send_true_to", "send_false_to") for el in root.iter(tag) if (el.text or "") == old)
    return names, hops, errors


def _foreign_reference(text: str, name: str, marker: str) -> bool:
    """True when another file mentions `>name<` beyond its own same-named step, hops and error handling."""
    total = text.count(marker)
    if not total:
        return False
    if "<!DOCTYPE" in text:
        return True
    try:
        tree = ET.fromstring(text)
    except (ET.ParseError, ValueError):
        return True
    return total != sum(_step_reference_counts(tree, name))


def _unique_name(base: str, taken: set[str]) -> str:
    if base not in taken:
        return base
    n = 2
    while f"{base} ({n})" in taken:
        n += 1
    return f"{base} ({n})"


def _step_items(root: Path, unit: EtlUnit, profile: Profile, texts: _Texts) -> list[PlanItem]:
    data = (root / unit.path).read_bytes()
    if b"<!DOCTYPE" in data:
        return []
    try:
        text, _codec, _bom = decode_xml(data)
        tree = ET.fromstring(data)
    except (ET.ParseError, UnicodeDecodeError, LookupError):
        return []
    taken = {s.name for s in unit.steps}
    items: list[PlanItem] = []
    for step in unit.steps:
        if not is_generic_step(unit, step, profile):
            continue
        suggestion = suggest_step_name(unit, step)
        if not suggestion or "${" in suggestion:
            continue
        new = _unique_name(suggestion, taken)
        taken.add(new)
        names, hops, errors = _step_reference_counts(tree, step.name)
        marker = f">{xml_escape(step.name)}<"
        total = text.count(marker)
        skip = ""
        if names != 1 or total != names + hops + errors:
            skip = UNSAFE_OTHER_FIELDS
        elif any(_foreign_reference(other, step.name, marker) for path, other in texts.text.items() if path != unit.path):
            skip = UNSAFE_OTHER_FILE
        items.append(
            PlanItem(
                "step",
                unit.path,
                step.name,
                new,
                "generic step name",
                (f"hops: {hops}, error handling: {errors}",),
                not skip,
                skip,
                count=names + hops + errors,
            )
        )
    return items


def _basename(path: str) -> str:
    return path.rsplit("/", 1)[-1]


def _split_ext(name: str) -> tuple[str, str]:
    stem, dot, ext = name.rpartition(".")
    return (stem, "." + ext) if dot else (name, "")


def _majority_stems(paths: list[str]) -> dict[str, str]:
    """Re-cased stem per path (only paths whose stem changes), by majority casing of each `_` token."""
    tokens = {p: _split_ext(_basename(p))[0].split("_") for p in paths}
    spellings: dict[str, Counter[str]] = {}
    for toks in tokens.values():
        for token in set(toks):
            spellings.setdefault(token.lower(), Counter())[token] += 1

    def pick(token: str) -> str:
        ranked = spellings[token.lower()].most_common()
        if len(ranked) < 2 or ranked[0][1] == ranked[1][1]:
            return token
        return ranked[0][0]

    changed = {}
    for path, toks in tokens.items():
        stem = "_".join(pick(t) for t in toks)
        if stem != "_".join(toks):
            changed[path] = stem
    return changed


def basename_swap(target: str, new_name: str) -> str:
    cut = max(target.rfind("/"), target.rfind("\\")) + 1
    return target[:cut] + new_name


def _mentions(text_lower: str, needle: str) -> int:
    low, esc = needle.lower(), xml_escape(needle).lower()
    return text_lower.count(low) + (text_lower.count(esc) if esc != low else 0)


class _Jobs:
    """Active jobs plus the exact <filename> span of each entry, shared by the file and path planners."""

    def __init__(self, root: Path, jobs: tuple[EtlJob, ...]) -> None:
        self.jobs = jobs
        self._spans: dict[str, list[tuple[int, int, str] | None] | None] = {}
        for job in jobs:
            try:
                text = decode_xml((root / job.path).read_bytes())[0]
            except (OSError, UnicodeDecodeError, LookupError):
                text = ""
            spans = entry_filename_spans(text)
            self._spans[job.path] = spans if spans is not None and len(spans) == len(job.entries) else None

    def problem(self, job: EtlJob, index: int) -> str:
        """Why entry `index` of `job` cannot be edited exactly ("" when its single <filename> holds its target)."""
        spans = self._spans.get(job.path)
        if spans is None:
            return UNSAFE_UNLOCATED
        span = spans[index]
        if span is None or unescape_text(span[2]) != job.entries[index].target:
            return UNSAFE_NOT_FILENAME
        return ""

    def raw(self, job_path: str, index: int) -> str:
        spans = self._spans.get(job_path)
        span = spans[index] if spans else None
        return span[2] if span else ""


def _first_problem(jobs: _Jobs, refs: list[tuple[EtlJob, int]]) -> str:
    return next((p for p in (jobs.problem(j, i) for j, i in refs) if p), "")


def _outside_mention(texts: _Texts, jobs: _Jobs, name: str, refs: list[tuple[EtlJob, int]]) -> str | None:
    """First active file mentioning `name` anywhere other than the job-entry <filename> elements that will be updated."""
    for path in sorted(texts.lower):
        expected = sum(_mentions(jobs.raw(j.path, i).lower(), name) for j, i in refs if j.path == path)
        if _mentions(texts.lower[path], name) != expected:
            return path
    return None


def _file_items(project: EtlProject, profile: Profile, jobs: _Jobs, texts: _Texts | None = None) -> list[PlanItem]:
    paths = [f.path for f in project.files if not f.obsolete and f.path.lower().endswith(_FILE_EXTENSIONS)]
    new_paths = {
        p: posixpath.join(posixpath.dirname(p), stem + _split_ext(_basename(p))[1]) for p, stem in _majority_stems(paths).items()
    }
    existing = Counter(f.path.lower() for f in project.files)
    planned = Counter(n.lower() for n in new_paths.values())
    pattern = profile.etl.file_name_pattern
    items: list[PlanItem] = []
    for path, new_path in new_paths.items():
        folder, old_name, new_name = posixpath.dirname(path), _basename(path), _basename(new_path)
        refs = [(job, i) for job in jobs.jobs for i, e in enumerate(job.entries) if e.resolved_path == path]
        skip = ""
        if existing[new_path.lower()] - (1 if new_path.lower() == path.lower() else 0) > 0 or planned[new_path.lower()] > 1:
            skip = f"collides case-insensitively with another file in {folder or '.'}"
        elif pattern and not re.fullmatch(pattern, new_name):
            skip = UNSAFE_PATTERN
        elif problem := _first_problem(jobs, refs):
            skip = problem
        elif texts is not None and (where := _outside_mention(texts, jobs, old_name, refs)) is not None:
            skip = f"referenced from {where} outside job entries; rename by hand"
        edits = tuple((j.path, i, j.entries[i].target, basename_swap(j.entries[i].target, new_name)) for j, i in refs)
        items.append(
            PlanItem(
                "file",
                path,
                old_name,
                new_name,
                "file name casing differs from most files",
                tuple(f"{j.path}#{j.entries[i].name}" for j, i in refs),
                not skip,
                skip,
                count=len(edits),
                edits=edits,
            )
        )
    return items


def _path_items(jobs: _Jobs, renamed: dict[str, str]) -> list[PlanItem]:
    by_key: dict[tuple[str, str], tuple[EtlJob, str | None, list[int]]] = {}
    for job in jobs.jobs:
        for i, e in enumerate(job.entries):
            if e.type in ("job", "transformation") and is_absolute_target(e.target):
                by_key.setdefault((job.path, e.target), (job, e.resolved_path, []))[2].append(i)
    items = []
    for (job_path, target), (job, resolved, indexes) in sorted(by_key.items(), key=lambda kv: kv[0]):
        refs = tuple(f"{job_path}#{job.entries[i].name}" for i in indexes)
        skip, new = "", ""
        if resolved is None:
            skip = UNSAFE_OUTSIDE
        else:
            final = renamed.get(resolved, resolved)
            new = f"{RELATIVE_DIR_VAR}/{posixpath.relpath(final, posixpath.dirname(job_path) or '.')}"
            skip = _first_problem(jobs, [(job, i) for i in indexes])
        edits = tuple((job_path, i, target, new) for i in indexes) if new else ()
        items.append(
            PlanItem("path", job_path, target, new, "absolute path in job entry", refs, not skip, skip, count=len(edits), edits=edits)
        )
    return items


def _obsolete_folders(project: EtlProject, profile: Profile) -> list[str]:
    patterns = [p.lower() for p in profile.etl.obsolete_dir_patterns]
    folders: set[str] = set()
    for f in project.files:
        if not f.obsolete:
            continue
        segments = f.path.split("/")[:-1]
        for i, seg in enumerate(segments):
            if any(p in seg.lower() for p in patterns):
                folders.add("/".join(segments[: i + 1]))
                break
    return sorted(folders)


def _same_device(root: Path, base: Path) -> bool:
    """True when a folder of `root` can be renamed into `base` (same drive / filesystem)."""
    if root.anchor.lower() != base.anchor.lower():
        return False
    probe = base
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    try:
        return os.stat(probe).st_dev == os.stat(root).st_dev
    except OSError:
        return False


def _folder_mention(texts: _Texts, project: EtlProject, folder: str) -> str | None:
    """First active file mentioning a file inside `folder` as `<folder name>/<path inside>` (any slash, any case)."""
    name = _basename(folder)
    needles = [f"{name}/{f.path[len(folder) + 1 :]}".lower() for f in project.files if f.path.startswith(folder + "/")]
    for path in sorted(texts.slashed):
        text = texts.slashed[path]
        if any(n in text or xml_escape(n) in text for n in needles):
            return path
    return None


def _move_items(root: Path, project: EtlProject, profile: Profile, jobs: _Jobs, texts: _Texts) -> list[PlanItem]:
    archive_dir = profile.etl.archive_dir.strip()
    base: Path | None = None
    if archive_dir:
        raw = Path(archive_dir)
        base = (raw if raw.is_absolute() else root.parent / raw).resolve()
    real_root = root.resolve()
    folders = _obsolete_folders(project, profile)
    targets = Counter((base / _basename(f)).as_posix().lower() for f in folders) if base is not None else Counter()
    items: list[PlanItem] = []
    for folder in folders:
        refs = tuple(
            f"{job.path}#{e.name}"
            for job in jobs.jobs
            for e in job.entries
            if e.resolved_path is not None and e.resolved_path.startswith(folder + "/")
        )
        new, skip = "", ""
        if base is None:
            skip = UNSAFE_NO_ARCHIVE
        else:
            target = base / _basename(folder)
            new = target.as_posix()
            if base == real_root or real_root in base.parents:
                skip = "etl.archive_dir must be outside the ETL folder"
            elif not _same_device(real_root, base):
                skip = UNSAFE_OTHER_DRIVE
            elif target.exists():
                skip = "target exists"
            elif targets[new.lower()] > 1:
                skip = "another obsolete folder moves to the same target"
            elif refs:
                skip = "referenced by active job entries"
            elif (where := _folder_mention(texts, project, folder)) is not None:
                skip = f"a file inside is referenced from {where}; move it by hand"
        items.append(PlanItem("move", folder, folder, new, "obsolete folder inside the active ETL tree", refs, not skip, skip))
    return items


def _drop_covered(item: PlanItem, covered: set[tuple[str, int]]) -> PlanItem:
    keep = [k for k, e in enumerate(item.edits) if (e[0], e[1]) not in covered]
    edits = tuple(item.edits[k] for k in keep)
    refs = tuple(item.references[k] for k in keep)
    return dataclasses.replace(item, references=refs, edits=edits, count=len(edits))


def build_plan(root: Path, profile: Profile, *, relative_paths: bool = False) -> RenamePlan:
    real = root.resolve()
    if real.parent == real:
        shown = str(real).encode("ascii", "replace").decode()
        raise SentinelError(f"refusing to organize the drive root {shown}; pass the ETL project folder instead")
    project = scan(root, profile)
    jobs = _Jobs(root, project.jobs)
    texts = _Texts(root, project)
    items: list[PlanItem] = []
    for unit in project.units:
        if unit.path.lower().endswith(".ktr"):
            items.extend(_step_items(root, unit, profile, texts))
    files = _file_items(project, profile, jobs, texts)
    if relative_paths:
        renamed = {i.path: posixpath.join(posixpath.dirname(i.path), i.new) for i in files if i.safe}
        paths = _path_items(jobs, renamed)
        covered = {(e[0], e[1]) for i in paths if i.safe for e in i.edits}  # the path item already writes the new name
        files = [_drop_covered(i, covered) for i in files]
        items.extend(paths)
    items.extend(files)
    items.extend(_move_items(root, project, profile, jobs, texts))
    items.sort(key=lambda i: (i.path, i.kind, i.old))
    return RenamePlan(str(root), tuple(items))
