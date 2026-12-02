"""Pentaho Data Integration reader (.ktr transformations, .kjb jobs). Pure parsing; no secrets kept."""

from __future__ import annotations

import xml.etree.ElementTree as ET
from pathlib import Path
from xml.parsers import expat

from sentinel.etl.model import (
    EtlConnection,
    EtlHop,
    EtlJob,
    EtlJobEntry,
    EtlStatement,
    EtlStep,
    EtlUnit,
    EtlWrite,
)
from sentinel.etl.readers.base import UnsafeXml, register
from sentinel.etl.redact import redact_sql
from sentinel.sql.analysis import referenced_tables, written_tables

_OPTION_KEYS = (
    "sql",
    "connection",
    "schema",
    "table",
    "truncate",
    "commit",
    "specify_fields",
    "use_batch",
    "execute_each_row",
    "limit",
)
_LOOKUP_TYPES = {"InsertUpdate": "upsert", "Update": "update", "Delete": "delete"}
_ENTRY_TYPES = {"TRANS": "transformation", "JOB": "job", "SQL": "sql", "MAIL": "mail", "SPECIAL": "start"}


def _text(parent: ET.Element | None, tag: str) -> str:
    if parent is None:
        return ""
    child = parent.find(tag)
    return (child.text or "").strip() if child is not None else ""


def _connections(root: ET.Element) -> tuple[EtlConnection, ...]:
    out = []
    for c in root.findall("connection"):
        if c.find("server") is None:
            continue  # step-level <connection> only carries the name
        server, port, database = _text(c, "server"), _text(c, "port"), _text(c, "database")
        password = _text(c, "password")
        out.append(
            EtlConnection(
                name=_text(c, "name"),
                kind=_text(c, "type"),
                host=server,
                database=database,
                has_stored_password=bool(password) and not password.startswith("${"),
                uses_variables="${" in (server + port + database),
            )
        )
    return tuple(out)


def _step_options(step: ET.Element, stype: str) -> tuple[tuple[str, str], ...]:
    pairs = []
    for key in _OPTION_KEYS:
        owner: ET.Element | None = step
        if stype in _LOOKUP_TYPES and key in ("schema", "table"):
            owner = step.find("lookup")
        child = owner.find(key) if owner is not None else None
        if child is not None:
            text = (child.text or "").strip()
            pairs.append((key, redact_sql(text) if key == "sql" else text))
    return tuple(pairs)


def _qualified(schema: str, table: str) -> str:
    return (f"{schema}.{table}" if schema else table).lower()


def _read_transformation(root: ET.Element, rel: str, folder_layer: str | None) -> EtlUnit:
    info = root.find("info")
    hops = [(_text(h, "from"), _text(h, "to"), _text(h, "enabled").upper() != "N") for h in root.findall("order/hop")]
    in_hops = {n for a, b, _ in hops for n in (a, b)}
    handled = {_text(e, "source_step") for e in root.findall("step_error_handling/error")}
    steps: list[EtlStep] = []
    reads: list[str] = []
    writes: list[EtlWrite] = []
    statements: list[EtlStatement] = []
    for s in root.findall("step"):
        name, stype = _text(s, "name"), _text(s, "type")
        options = _step_options(s, stype)
        opt = dict(options)
        steps.append(EtlStep(name, stype, True, name in in_hops or stype == "ExecSQL", options, name in handled))
        sql = opt.get("sql", "")
        if stype == "TableInput":
            statements.append(EtlStatement(sql, name, "source"))
            reads.extend(sorted(referenced_tables(sql)))
        elif stype == "ExecSQL":
            statements.append(EtlStatement(sql, name, "exec"))
            written = written_tables(sql)
            writes.extend(EtlWrite(t, m, name) for t, m in written.items())
            reads.extend(sorted(referenced_tables(sql) - set(written)))
        elif stype == "TableOutput" or stype in _LOOKUP_TYPES:
            truncate = opt.get("truncate", "").upper() == "Y"
            mode = _LOOKUP_TYPES.get(stype) or ("truncate_insert" if truncate else "insert")
            table = _qualified(opt.get("schema", ""), opt.get("table", ""))
            if table:
                writes.append(EtlWrite(table, mode, name))
    return EtlUnit(
        path=rel,
        kind="pentaho_transformation",
        name=_text(info, "name"),
        description=_text(info, "description"),
        folder_layer=folder_layer,
        steps=tuple(steps),
        connections=_connections(root),
        reads=tuple(dict.fromkeys(reads)),
        writes=tuple(writes),
        statements=tuple(statements),
        disabled_hops=tuple((a, b) for a, b, enabled in hops if not enabled),
    )


def _read_job(root: ET.Element, rel: str, folder_layer: str | None) -> EtlJob:
    entries = []
    for e in root.findall("entries/entry"):
        target = _text(e, "filename")
        if not target:
            leaf = _text(e, "transname") or _text(e, "jobname")
            directory = _text(e, "directory")
            target = f"{directory}/{leaf}" if leaf and directory else leaf
        entries.append(EtlJobEntry(_text(e, "name"), _ENTRY_TYPES.get(_text(e, "type"), "other"), target, None))
    hops = []
    for h in root.findall("hops/hop"):
        if _text(h, "unconditional").upper() == "Y":
            cond = "always"
        else:
            cond = "success" if _text(h, "evaluation").upper() == "Y" else "failure"
        hops.append(EtlHop(_text(h, "from"), _text(h, "to"), cond, _text(h, "enabled").upper() != "N"))
    return EtlJob(
        path=rel,
        name=_text(root, "name"),
        description=_text(root, "description"),
        folder_layer=folder_layer,
        entries=tuple(entries),
        hops=tuple(hops),
        has_logging=bool(_text(root.find("job-log-table"), "table")),
        parameters=tuple(n for n in (_text(p, "name") for p in root.findall("parameters/parameter")) if n),
        connections=_connections(root),
    )


def _parse(data: bytes, rel: str) -> ET.Element:
    """Parse with DTD/entity declarations rejected at the parser level (any encoding)."""

    def reject(*_args: object) -> None:
        raise UnsafeXml(rel)

    guard = expat.ParserCreate()  # the C XMLParser hides its expat object, so pre-scan with our own
    guard.StartDoctypeDeclHandler = reject
    guard.EntityDeclHandler = reject
    try:
        guard.Parse(data, True)
    except expat.ExpatError:
        pass  # malformed XML: ET.fromstring below reports it as ParseError
    return ET.fromstring(data)


class PentahoReader:
    name = "pentaho"
    patterns = ("*.ktr", "*.kjb")

    def read(self, path: Path, rel: str, folder_layer: str | None) -> EtlUnit | EtlJob:
        data = path.read_bytes()
        if b"<!DOCTYPE" in data:
            raise UnsafeXml(rel)
        root = _parse(data, rel)
        if root.tag == "job":
            return _read_job(root, rel, folder_layer)
        if root.tag == "transformation":
            return _read_transformation(root, rel, folder_layer)
        raise ValueError(f"unexpected root element <{root.tag}>")


register(PentahoReader())
