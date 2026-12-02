"""Inspect a pg_dump file (custom or plain) without Docker or a database."""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from sentinel.errors import SentinelError

_IDENT = r'(?:"(?:[^"]|"")+"|[A-Za-z_][\w$]*)'
_OWNER_RE = re.compile(rf"\bOWNER\s+TO\s+({_IDENT})\s*;", re.IGNORECASE)
_GRANT_RE = re.compile(
    r"^\s*(?:ALTER\s+DEFAULT\s+PRIVILEGES\b.*?\s)?GRANT\b.*\sTO\s+(.+?)(?:\s+WITH\s+(?:GRANT|ADMIN)\s+OPTION)?"
    r"(?:\s+GRANTED\s+BY\s+.+?)?\s*;\s*$",
    re.IGNORECASE,
)
_REVOKE_RE = re.compile(
    r"^\s*(?:ALTER\s+DEFAULT\s+PRIVILEGES\b.*?\s)?REVOKE\b.*\sFROM\s+(.+?)"
    r"(?:\s+GRANTED\s+BY\s+.+?)?(?:\s+(?:CASCADE|RESTRICT))?\s*;\s*$",
    re.IGNORECASE,
)
_POLICY_RE = re.compile(
    r"^\s*CREATE\s+POLICY\b.*?\sTO\s+(.+?)(?=\s+(?:USING|WITH\s+CHECK)\b|\s*;\s*$)",
    re.IGNORECASE,
)
_NOT_ROLES = frozenset({"PUBLIC", "CURRENT_USER", "SESSION_USER", "CURRENT_ROLE"})
_DEFPRIV_RE = re.compile(rf"\bALTER\s+DEFAULT\s+PRIVILEGES\s+FOR\s+ROLE\s+({_IDENT})", re.IGNORECASE)
_IDENT_RE = re.compile(_IDENT)
_VERSION_RE = re.compile(r"^--\s*Dumped from database version\s+(\d+)", re.IGNORECASE)
_CONNECT_RE = re.compile(rf"^\\connect\s+(?:-reuse-previous=\w+\s+)?({_IDENT})", re.IGNORECASE)
_CREATEDB_RE = re.compile(rf"^CREATE\s+DATABASE\s+({_IDENT})", re.IGNORECASE)


# custom-archive version -> pg_dump major that wrote it (the restoring pg_restore must be at least this new)
_ARCHIVE_PG = {(1, 15): 16, (1, 16): 17}


@dataclass(frozen=True)
class DumpInfo:
    format: Literal["custom", "plain"]
    server_major: int | None
    dbname: str | None
    roles: frozenset[str]


def _unquote(ident: str) -> str:
    if ident.startswith('"') and ident.endswith('"'):
        return ident[1:-1].replace('""', '"')
    return ident


def _line_roles(line: str) -> Iterable[str]:
    for m in _OWNER_RE.finditer(line):
        yield _unquote(m.group(1))
    for m in _DEFPRIV_RE.finditer(line):
        yield _unquote(m.group(1))
    for rx in (_GRANT_RE, _REVOKE_RE, _POLICY_RE):
        g = rx.match(line)
        if g:
            for m in _IDENT_RE.finditer(g.group(1)):
                yield _unquote(m.group(0))


def _clean(roles: Iterable[str]) -> frozenset[str]:
    return frozenset(r for r in roles if r.upper() not in _NOT_ROLES)


def roles_from_sql(text: str) -> frozenset[str]:
    found: set[str] = set()
    for line in text.splitlines():
        found.update(_line_roles(line))
    return _clean(found)


class _Reader:
    def __init__(self, data: bytes, pos: int = 0) -> None:
        self.data, self.pos = data, pos

    def byte(self) -> int:
        if self.pos >= len(self.data):
            raise ValueError("truncated")
        b = self.data[self.pos]
        self.pos += 1
        return b

    def raw(self, n: int) -> bytes:
        if n < 0 or self.pos + n > len(self.data):
            raise ValueError("truncated")
        out = self.data[self.pos : self.pos + n]
        self.pos += n
        return out

    def int_(self, size: int) -> int:
        sign = self.byte()
        value = int.from_bytes(self.raw(size), "little")
        return -value if sign else value

    def str_(self, size: int) -> str | None:
        n = self.int_(size)
        if n == -1:
            return None
        return self.raw(n).decode("utf-8", errors="replace")


def _major(version: str | None) -> int | None:
    m = re.match(r"\s*(\d+)", version or "")
    return int(m.group(1)) if m else None


def _inspect_custom(path: Path) -> DumpInfo:
    try:
        with path.open("rb") as fh:
            data = fh.read(64 * 1024)
        r = _Reader(data, 5)
        vmaj, vmin, _vrev = r.byte(), r.byte(), r.byte()
        int_size, _off_size, _fmt = r.byte(), r.byte(), r.byte()
        if (vmaj, vmin) >= (1, 15):
            r.byte()
        else:
            r.int_(int_size)
        for _ in range(7):
            r.int_(int_size)
        dbname = r.str_(int_size)
        server = r.str_(int_size)
        major = _major(server)
        implied = _ARCHIVE_PG.get((vmaj, vmin), 17 if (vmaj, vmin) > (1, 16) else None)
        if implied is not None:
            major = max(major or 0, implied)
        return DumpInfo("custom", major, dbname or None, frozenset())
    except (ValueError, OverflowError):
        return DumpInfo("custom", None, None, frozenset())


def _inspect_plain(path: Path) -> DumpInfo:
    major: int | None = None
    dbname: str | None = None
    roles: set[str] = set()
    with path.open("r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if major is None:
                m = _VERSION_RE.match(line)
                if m:
                    major = int(m.group(1))
            if dbname is None:
                m = _CONNECT_RE.match(line) or _CREATEDB_RE.match(line)
                if m:
                    dbname = _unquote(m.group(1))
            roles.update(_line_roles(line))
    return DumpInfo("plain", major, dbname, _clean(roles))


def inspect_dump(path: Path) -> DumpInfo:
    path = Path(path)
    try:
        with path.open("rb") as fh:
            head = fh.read(4096)
    except OSError as exc:
        raise SentinelError(f"cannot read dump file {path.name}: {exc.strerror}; check the path") from exc
    if head[:5] == b"PGDMP":
        return _inspect_custom(path)
    if b"-- PostgreSQL database dump" in head:
        return _inspect_plain(path)
    raise SentinelError(
        f"not a pg_dump file (custom or plain SQL): {path.name}; "
        "create one with pg_dump -Fc or pg_dump -f file.sql"
    )
