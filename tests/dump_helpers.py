"""Synthetic pg_dump custom-format headers for tests."""

from __future__ import annotations


def w_int(n: int, size: int = 4) -> bytes:
    sign = 1 if n < 0 else 0
    return bytes([sign]) + abs(n).to_bytes(size, "little")


def w_str(s: str | None) -> bytes:
    if s is None:
        return w_int(-1)
    raw = s.encode()
    return w_int(len(raw)) + raw


def custom_header(vmin: int, dbname="appdb", server="17.7 (Debian 17.7-1)") -> bytes:
    out = b"PGDMP" + bytes([1, vmin, 0, 4, 8, 1])
    out += w_int(0) if (1, vmin) < (1, 15) else bytes([0])
    out += b"".join(w_int(v) for v in (1, 2, 3, 4, 5, 6, 7))
    out += w_str(dbname) + w_str(server) + w_str("17.7")
    return out
