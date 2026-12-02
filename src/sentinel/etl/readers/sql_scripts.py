"""Plain SQL script reader (*.sql). Pure parsing; statements are split with sqlglot."""

from __future__ import annotations

from pathlib import Path

from sentinel.etl.model import EtlStatement, EtlUnit, EtlWrite
from sentinel.etl.readers.base import register
from sentinel.etl.redact import redact_sql
from sentinel.sql.analysis import parse_sql, referenced_tables, written_tables


def _description(text: str) -> str:
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        return stripped[2:].strip() if stripped.startswith("--") else ""
    return ""


def _merged_writes(sqls: list[str]) -> dict[str, str]:
    """Per-table write mode over the whole script; a reload (truncate + insert) stays `truncate_insert`."""
    out: dict[str, str] = {}
    for sql in sqls:
        for table, mode in written_tables(sql).items():
            previous = out.get(table)
            if {previous, mode} == {"truncate", "insert"}:
                out[table] = "truncate_insert"
            elif previous != "truncate_insert":
                out[table] = mode
    return out


class SqlScriptReader:
    name = "sql"
    patterns = ("*.sql",)

    def read(self, path: Path, rel: str, folder_layer: str | None) -> EtlUnit:
        text = path.read_text(encoding="utf-8-sig", errors="replace")
        parsed = parse_sql(text)
        notes: tuple[str, ...] = ()
        if parsed.error is None:
            sqls = [s.sql(dialect="postgres") for s in parsed.statements]
        else:
            sqls = [text]
            notes = ("parsed as raw text (sql unparseable)",)
        statements = tuple(EtlStatement(redact_sql(sql), f"stmt {i}", "script") for i, sql in enumerate(sqls, 1))
        written = _merged_writes(sqls)
        writes = tuple(EtlWrite(table, mode, "script") for table, mode in written.items())
        reads = tuple(sorted(referenced_tables(text) - set(written)))
        return EtlUnit(
            path=rel,
            kind="sql_script",
            name=path.stem,
            description=_description(text),
            folder_layer=folder_layer,
            reads=reads,
            writes=writes,
            statements=statements,
            notes=notes,
        )


register(SqlScriptReader())
