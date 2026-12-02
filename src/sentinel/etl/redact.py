"""Password redaction for SQL text kept in the ETL snapshot. Pure functions, no I/O."""

from __future__ import annotations

import re

_MASK = "***"
_QUOTED = r"'(?:[^']|'')*'"
# ALTER ROLE x [ENCRYPTED] PASSWORD '...' (escaped '' allowed)
_PASSWORD_KW = re.compile(rf"(\bPASSWORD\s+){_QUOTED}", re.IGNORECASE)
# conninfo / dblink strings: password='a b' (also inside a quoted SQL literal, with doubled quotes) or password=secret
_CONNINFO_QUOTED = re.compile(r"(\bpassword\s*=\s*)(?:''(?:[^']|'(?!'))*''|" + _QUOTED + r")", re.IGNORECASE)
_CONNINFO_BARE = re.compile(r"(\bpassword\s*=\s*)(?!\*\*\*)[^\s'\";&]+", re.IGNORECASE)
# scheme://user:secret@host
_URL = re.compile(r"(://[^\s:/@'\"]*:)[^\s@/'\"]+(@)")


def redact_sql(sql: str) -> str:
    """Mask passwords in SQL text: PASSWORD '...' clauses, conninfo `password=...` and `user:pw@` in URLs."""
    if not sql:
        return sql
    sql = _PASSWORD_KW.sub(lambda m: f"{m.group(1)}'{_MASK}'", sql)
    sql = _CONNINFO_QUOTED.sub(lambda m: f"{m.group(1)}{_MASK}", sql)
    sql = _CONNINFO_BARE.sub(lambda m: f"{m.group(1)}{_MASK}", sql)
    return _URL.sub(lambda m: f"{m.group(1)}{_MASK}{m.group(2)}", sql)
