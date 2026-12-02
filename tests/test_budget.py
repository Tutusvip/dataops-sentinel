import pytest

from sentinel.budget import (
    TRUNCATION_NOTE,
    CallLimiter,
    LimitExceeded,
    cell,
    clip,
    decode_cursor,
    encode_cursor,
    estimate_tokens,
    fit_rows,
)
from sentinel.errors import SentinelError
from sentinel.formatting import FINDING_HEADER


def test_estimate_tokens_is_conservative() -> None:
    assert estimate_tokens("a" * 35) == 10
    assert estimate_tokens("a" * 36) == 11
    assert estimate_tokens("") == 0


def test_cursor_roundtrip_and_invalid_cursor() -> None:
    assert decode_cursor(encode_cursor(40)) == 40
    assert decode_cursor(None) == 0
    assert decode_cursor("") == 0
    with pytest.raises(SentinelError, match="invalid cursor"):
        decode_cursor("zzz!")


def test_cell_escapes_separators_and_clips() -> None:
    assert cell("a|b\nc") == "a/b c"
    assert cell(None) == ""
    long_cell = cell("x" * 500)
    assert len(long_cell) == 160
    assert long_cell.endswith("...")


def _rows(n: int, message: str = "table has no primary key") -> list[list[object]]:
    return [[i, "HIGH", "STR_NO_PK", f"app.table_{i}", message] for i in range(n)]


def test_fit_rows_stops_at_budget_and_emits_a_cursor() -> None:
    page = fit_rows("pre", FINDING_HEADER, _rows(200), max_tokens=500, total=1000, offset=0)
    assert page.truncated
    assert 0 < page.shown < 200
    assert estimate_tokens(page.text) <= 500
    assert f"next_cursor: {encode_cursor(page.shown)}" in page.text
    assert TRUNCATION_NOTE in page.text


def test_fit_rows_always_shows_at_least_one_row() -> None:
    page = fit_rows("pre", FINDING_HEADER, _rows(3, "y" * 5000), max_tokens=60, total=3, offset=0)
    assert page.shown == 1


def test_fit_rows_has_no_cursor_on_the_last_page() -> None:
    page = fit_rows("pre", FINDING_HEADER, _rows(2), max_tokens=4000, total=2, offset=0)
    assert "next_cursor" not in page.text
    assert not page.truncated


def test_clip() -> None:
    assert clip("short", 500) == ("short", False)
    text, truncated = clip("x" * 10_000, 500)
    assert truncated
    assert estimate_tokens(text) <= 500
    assert text.endswith(TRUNCATION_NOTE)


def test_call_limiter_is_per_session() -> None:
    limiter = CallLimiter(2)
    limiter.hit("a")
    limiter.hit("a")
    with pytest.raises(LimitExceeded, match="limit of 2 calls"):
        limiter.hit("a")
    limiter.hit("b")


def test_decode_cursor_rejects_absurd_offsets() -> None:
    assert decode_cursor(encode_cursor(10**9)) == 10**9
    with pytest.raises(SentinelError, match="invalid cursor"):
        decode_cursor(encode_cursor(10**9 + 1))


@pytest.mark.parametrize("max_tokens", [0, 1, 5, 18, 19, 20])
def test_clip_never_exceeds_tiny_budgets(max_tokens: int) -> None:
    text, truncated = clip("x" * 10_000, max_tokens)
    assert truncated
    assert estimate_tokens(text) <= max_tokens
