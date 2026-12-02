"""Token accounting: estimates, cursors, row fitting, clipping and per-session call limits."""

from __future__ import annotations

import base64
import binascii
import math
import unicodedata
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass

from sentinel.errors import SentinelError

CHARS_PER_TOKEN = 3.5
MAX_CELL = 160
TRUNCATION_NOTE = "(truncated by max_response_tokens; use next_cursor or export_report)"
TRUNCATION_NOTE_ANALYSIS = "(truncated by max_response_tokens; use next_cursor or narrower filters)"
MAX_CURSOR_OFFSET = 10**9
_RESERVE_CHARS = len(TRUNCATION_NOTE) + 40  # room for the cursor line and the note


class LimitExceeded(SentinelError):
    """The session used up budgets.max_tool_calls_per_session."""


_PUNCT = str.maketrans(
    {
        "\u2013": "-",
        "\u2014": "-",
        "\u2212": "-",
        "\u2018": "'",
        "\u2019": "'",
        "\u201c": '"',
        "\u201d": '"',
        "\u2026": "...",
        "\u00a0": " ",
        "\u2022": "*",
    }
)


def to_ascii(text: str) -> str:
    """Fold text to ASCII: common punctuation mapped, accents dropped, anything else becomes '?'."""
    if text.isascii():
        return text
    decomposed = unicodedata.normalize("NFKD", text.translate(_PUNCT))
    kept = (c for c in decomposed if not unicodedata.combining(c))
    return "".join(c if c.isascii() else "?" for c in kept)


def estimate_tokens(text: str) -> int:
    return math.ceil(len(text) / CHARS_PER_TOKEN)


def encode_cursor(offset: int) -> str:
    return base64.urlsafe_b64encode(f"o:{offset}".encode()).decode().rstrip("=")


def decode_cursor(cursor: str | None) -> int:
    if not cursor:
        return 0
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode()
        prefix, value = raw.split(":", 1)
        offset = int(value)
    except (binascii.Error, UnicodeDecodeError, ValueError) as exc:
        raise SentinelError("invalid cursor; pass next_cursor exactly as returned") from exc
    if prefix != "o" or offset < 0 or offset > MAX_CURSOR_OFFSET:
        raise SentinelError("invalid cursor; pass next_cursor exactly as returned")
    return offset


def cell(value: object, max_len: int = MAX_CELL) -> str:
    text = "" if value is None else str(value).replace("|", "/").replace("\r", " ").replace("\n", " ")
    return text if len(text) <= max_len else text[: max_len - 3] + "..."


@dataclass(frozen=True)
class Page:
    text: str
    shown: int
    truncated: bool


def fit_rows(
    preamble: str,
    header: Sequence[str],
    rows: Sequence[Sequence[object]],
    *,
    max_tokens: int,
    total: int,
    offset: int,
    note: str = TRUNCATION_NOTE,
) -> Page:
    lines = [preamble, "|".join(header)]
    budget_chars = int(max_tokens * CHARS_PER_TOKEN) - _RESERVE_CHARS
    used = sum(len(line) + 1 for line in lines)
    shown, truncated = 0, False
    for row in rows:
        line = "|".join(cell(v) for v in row)
        if shown > 0 and used + len(line) + 1 > budget_chars:
            truncated = True
            break
        lines.append(line)
        used += len(line) + 1
        shown += 1
    if offset + shown < total:
        lines.append(f"next_cursor: {encode_cursor(offset + shown)}")
    if truncated:
        lines.append(note)
    return Page("\n".join(lines), shown, truncated)


def clip(text: str, max_tokens: int, note: str = TRUNCATION_NOTE) -> tuple[str, bool]:
    limit = int(max_tokens * CHARS_PER_TOKEN)
    if len(text) <= limit:
        return text, False
    if limit <= len(note):
        return note[:limit], True
    return text[: limit - len(note) - 1] + "\n" + note, True


class CallLimiter:
    def __init__(self, max_calls: int, export_hint: bool = True) -> None:
        self.max_calls = max_calls
        self.export_hint = export_hint
        self._counts: defaultdict[str, int] = defaultdict(int)

    def hit(self, key: str) -> None:
        self._counts[key] += 1
        if self._counts[key] > self.max_calls:
            raise LimitExceeded(
                f"session limit of {self.max_calls} calls reached (budgets.max_tool_calls_per_session); "
                + ("export_report has the full results" if self.export_hint else "start a new session to continue")
            )
