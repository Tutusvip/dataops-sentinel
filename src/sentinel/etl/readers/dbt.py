"""dbt model reader. Jinja is never rendered: ref/source/this are replaced textually, the rest is dropped."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from sentinel.etl.model import EtlStatement, EtlUnit, EtlWrite
from sentinel.etl.readers.base import ScanContext, register
from sentinel.etl.redact import redact_sql
from sentinel.sql.analysis import parse_sql, referenced_tables

_MAX_YML = 5 * 1024 * 1024
_COMMENT = re.compile(r"\{#.*?#\}", re.DOTALL)
_BLOCK = re.compile(r"\{%.*?%\}", re.DOTALL)
_CONFIG = re.compile(r"\{\{-?\s*config\s*\((.*?)\)\s*-?\}\}", re.DOTALL)
_KWARG = re.compile(r"""\b(materialized|schema|alias)\s*=\s*(['"])(.*?)\2""")
_QUOTED = r"""\s*['"]([^'"]+)['"]\s*"""
_REF = re.compile(r"\{\{-?\s*ref\s*\(" + _QUOTED + r"""(?:,\s*['"]([^'"]+)['"])?\s*(?:,[^)]*)?\)\s*-?\}\}""")
_SOURCE = re.compile(r"\{\{-?\s*source\s*\(" + _QUOTED + r"," + _QUOTED + r"\)\s*-?\}\}")
_THIS = re.compile(r"\{\{-?\s*this\s*-?\}\}")
_OTHER = re.compile(r"\{\{.*?\}\}", re.DOTALL)
_ENABLED = re.compile(r"\benabled\s*=\s*(true|false)\b", re.IGNORECASE)
_SENTINEL = "__jinja_expr__"
_VIEW_LIKE = {"view", "ephemeral", "materialized_view"}


@dataclass
class _Project:
    folder_config: dict[str, Any]
    sources: dict[tuple[str, str], str] = field(default_factory=dict)  # (source, table) -> schema.table
    source_schemas: dict[str, str] = field(default_factory=dict)
    yml_models: dict[str, tuple[str, dict[str, Any]]] = field(default_factory=dict)  # name -> (description, config)
    targets: dict[str, str] = field(default_factory=dict)  # model name -> qualified target
    schema_note_done: bool = False
    base_config: dict[str, Any] = field(default_factory=dict)  # scalar `+key` entries directly under `models:`
    pending_notes: list[str] = field(default_factory=list)  # project-level remarks, emitted with the first model


def _load_yaml(path: Path, notes: list[str] | None = None, label: str = "") -> Any:
    try:
        if path.stat().st_size > _MAX_YML:
            return None
        return yaml.safe_load(path.read_text(encoding="utf-8-sig", errors="replace"))
    except (RecursionError, MemoryError):
        if notes is not None:
            notes.append(f"{label} yaml nested too deeply; ignored")
        return None
    except (OSError, yaml.YAMLError):
        return None


def _dicts(value: Any) -> list[dict[str, Any]] | None:
    """The mappings of a YAML list; None (so the caller can note it) when the value is not a list of mappings."""
    if value is None:
        return []
    if not isinstance(value, list):
        return None
    items = [v for v in value if isinstance(v, dict)]
    return items if len(items) == len(value) else None


def _disabled(config: dict[str, Any]) -> bool:
    return str(config.get("enabled", True)).strip().lower() in ("false", "0", "no")


def _clean_config(raw: Any) -> dict[str, Any]:
    """Config keys of a dbt node: `+key` and (as dbt allows) plain scalar keys; dict values are sub-folders."""
    if not isinstance(raw, dict):
        return {}
    return {str(k).lstrip("+"): v for k, v in raw.items() if not isinstance(v, dict)}


def _folder_config(tree: Any, folders: list[str]) -> dict[str, Any]:
    out = _clean_config(tree)
    node = tree
    for folder in folders:
        node = node.get(folder) if isinstance(node, dict) else None
        if not isinstance(node, dict):
            break
        out.update(_clean_config(node))
    return out


def _file_config(sql: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for call in _CONFIG.findall(sql):
        out.update({k: v for k, _q, v in _KWARG.findall(call)})
        for flag in _ENABLED.findall(call):
            out["enabled"] = flag.lower()
    return out


def _target(name: str, config: dict[str, Any], target_schema: str) -> tuple[str, str | None]:
    """Qualified target of a model (dbt's default generate_schema_name) and the custom schema that was assumed."""
    alias = str(config.get("alias") or name).lower()
    custom = str(config["schema"]).lower() if config.get("schema") else ""
    if custom:
        schema = f"{target_schema}_{custom}" if target_schema else custom
    else:
        schema = target_schema
    return (f"{schema}.{alias}" if schema else alias), (custom if custom and not target_schema else None)


class _Loader:
    def __init__(self, ctx: ScanContext, proj: str) -> None:
        self.base = ctx.root / proj if proj else ctx.root
        self.model_paths = ctx.dbt_projects[proj]
        self.target_schema = ctx.profile.etl.dbt_target_schema.strip().lower()

    def model_folders(self, file: Path) -> list[str]:
        for mp in self.model_paths:
            try:
                return list(file.relative_to(self.base / mp).parts[:-1])
            except ValueError:
                continue
        return []

    def config_of(self, project: _Project, file: Path, sql: str) -> dict[str, Any]:
        config = dict(project.base_config)
        config.update(_folder_config(project.folder_config, self.model_folders(file)))
        config.update(_clean_config(project.yml_models.get(file.stem, ("", {}))[1]))
        config.update(_file_config(sql))
        return config

    def load(self) -> _Project:
        data = _load_yaml(self.base / "dbt_project.yml")
        data = data if isinstance(data, dict) else {}
        models = data.get("models")
        tree = models.get(str(data.get("name") or "")) if isinstance(models, dict) else None
        project = _Project(tree if isinstance(tree, dict) else {})
        if isinstance(models, dict):
            project.base_config = {k[1:]: v for k, v in models.items() if isinstance(k, str) and k.startswith("+") and not isinstance(v, dict)}
        sql_files: list[Path] = []
        for mp in self.model_paths:
            folder = self.base / mp
            if not folder.is_dir():
                continue
            for file in sorted(folder.rglob("*")):
                if not file.is_file():
                    continue
                if file.suffix.lower() in (".yml", ".yaml"):
                    self._read_yml(project, file, file.relative_to(self.base).as_posix())
                elif file.suffix.lower() == ".sql":
                    sql_files.append(file)
        for file in sql_files:  # second pass: every model target is known before any ref() is replaced
            try:
                sql = file.read_text(encoding="utf-8-sig", errors="replace")
            except OSError:
                continue
            config = self.config_of(project, file, sql)
            if _disabled(config):
                continue
            target, _ = _target(file.stem, config, self.target_schema)
            project.targets.setdefault(file.stem, target)
        return project

    @staticmethod
    def _read_yml(project: _Project, file: Path, label: str) -> None:
        data = _load_yaml(file, project.pending_notes, label)
        if not isinstance(data, dict):
            return
        odd = False
        sources = _dicts(data.get("sources"))
        odd |= sources is None
        for src in sources or []:
            if not src.get("name"):
                continue
            sname = str(src["name"])
            schema = str(src.get("schema") or sname).lower()
            project.source_schemas[sname] = schema
            tables = _dicts(src.get("tables"))
            odd |= tables is None
            for tbl in tables or []:
                if tbl.get("name"):
                    ident = str(tbl.get("identifier") or tbl["name"]).lower()
                    project.sources[(sname, str(tbl["name"]))] = f"{schema}.{ident}"
        models = _dicts(data.get("models"))
        odd |= models is None
        for model in models or []:
            if model.get("name"):
                desc = model.get("description")
                config = model.get("config")
                project.yml_models[str(model["name"])] = (
                    desc.strip() if isinstance(desc, str) else "",
                    config if isinstance(config, dict) else {},
                )
        if odd:
            project.pending_notes.append(f"{label} has unexpected yaml shape (sources/tables/models must be lists of mappings); parts ignored")


def _replace_jinja(sql: str, project: _Project, own: str) -> tuple[str, bool]:
    text = _COMMENT.sub("", sql)
    stripped = bool(_BLOCK.search(text))
    text = _BLOCK.sub("", text)
    text = _CONFIG.sub("", text)

    def ref(m: re.Match[str]) -> str:
        model = m.group(2) or m.group(1)
        return project.targets.get(model, model)

    def source(m: re.Match[str]) -> str:
        key = (m.group(1), m.group(2))
        return project.sources.get(key) or f"{project.source_schemas.get(key[0], key[0]).lower()}.{key[1]}"

    text = _REF.sub(ref, text)
    text = _SOURCE.sub(source, text)
    text = _THIS.sub(own, text)
    return _OTHER.sub(_SENTINEL, text).strip(), stripped


class DbtReader:
    name = "dbt"
    patterns: tuple[str, ...] = ()  # files are claimed through the project context, never by pattern
    uses_context = True

    def claims(self, rel: str, ctx: ScanContext) -> bool:
        return rel.lower().endswith(".sql") and ctx.dbt_project_of(rel) is not None

    def read(self, path: Path, rel: str, folder_layer: str | None, ctx: ScanContext) -> EtlUnit | None:
        proj = ctx.dbt_project_of(rel) or ""
        loader = _Loader(ctx, proj)
        key = f"dbt:{proj}"
        if key not in ctx.cache:
            ctx.cache[key] = loader.load()
        project: _Project = ctx.cache[key]
        if not ctx.in_dbt_models(rel):
            return None  # macros, analyses, tests, snapshots, seeds: claimed so no other reader takes them, but no unit
        sql = path.read_text(encoding="utf-8-sig", errors="replace")
        config = loader.config_of(project, path, sql)
        if _disabled(config):
            return None
        target, assumed = _target(path.stem, config, loader.target_schema)
        notes: list[str] = list(project.pending_notes)
        project.pending_notes.clear()
        if assumed and not project.schema_note_done:
            project.schema_note_done = True
            notes.append(f"schema assumed '{assumed}' (set etl.dbt_target_schema for dbt's <target>_{assumed} naming)")
        replaced, stripped = _replace_jinja(sql, project, target)
        if stripped:
            notes.append("jinja control flow stripped")
        if parse_sql(replaced).error is not None:
            notes.append("parsed as raw text (sql unparseable)")
        materialized = str(config.get("materialized") or "view").lower()
        writes: tuple[EtlWrite, ...] = ()
        defines: tuple[str, ...] = ()
        if materialized == "table":
            writes = (EtlWrite(target, "truncate_insert", "model"),)
        elif materialized == "incremental":
            writes = (EtlWrite(target, "merge", "model"),)
        elif materialized in _VIEW_LIKE:
            defines = (target,)
        else:
            writes = (EtlWrite(target, "unknown", "model"),)
        return EtlUnit(
            path=rel,
            kind="dbt_model",
            name=target.rsplit(".", 1)[-1],
            description=project.yml_models.get(path.stem, ("", {}))[0],
            folder_layer=folder_layer,
            reads=tuple(sorted(t for t in referenced_tables(replaced) - {target} if _SENTINEL not in t)),
            writes=writes,
            statements=(EtlStatement(redact_sql(replaced.replace(_SENTINEL, "NULL")), "model", "source"),),
            notes=tuple(notes),
            defines=defines,
        )


register(DbtReader())
