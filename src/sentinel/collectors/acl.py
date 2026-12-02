"""Pure parser for PostgreSQL ACL items (aclitem text)."""

from __future__ import annotations

PRIVILEGES = {
    "r": "SELECT",
    "a": "INSERT",
    "w": "UPDATE",
    "d": "DELETE",
    "D": "TRUNCATE",
    "x": "REFERENCES",
    "t": "TRIGGER",
    "m": "MAINTAIN",
}


def _split_items(acl: str) -> list[str]:
    items: list[str] = []
    buf: list[str] = []
    quoted = False
    for ch in acl:
        if ch == '"':
            quoted = not quoted
            buf.append(ch)
        elif ch == "," and not quoted:
            items.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
    if buf:
        items.append("".join(buf))
    return [i for i in items if i]


def _parse_item(item: str) -> tuple[str, str]:
    """Split 'grantee=privs/grantor' (grantee may be quoted) into (grantee, privs)."""
    if item.startswith('"'):
        i = 1
        while i < len(item):
            if item[i] == '"':
                if item[i + 1 : i + 2] == '"':
                    i += 2
                    continue
                break
            i += 1
        grantee = item[1:i].replace('""', '"')
        rest = item[i + 1 :]
    else:
        grantee, _, rest = item.partition("=")
        rest = "=" + rest if "=" in item else ""
    privs = rest[1:].split("/", 1)[0] if rest.startswith("=") else ""
    return grantee, privs


def parse_acl(acl: str) -> list[tuple[str, str]]:
    """Parse 'grantee=privs/grantor,...' into [(grantee, "PRIV1,PRIV2")]; empty grantee is PUBLIC."""
    out: list[tuple[str, str]] = []
    for item in _split_items(acl):
        grantee, privs = _parse_item(item)
        out.append((grantee or "PUBLIC", ",".join(PRIVILEGES[c] for c in privs if c in PRIVILEGES)))
    return out
