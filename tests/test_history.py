import pytest
from factories import snap

from sentinel.errors import SentinelError
from sentinel.history import resolve_pair
from sentinel.store import Store


def _run(store: Store, target: str | None) -> int:
    run_id = store.create_run("h", target)
    store.complete_run(run_id, snap(), {}, [], [])
    return run_id


def test_defaults_resolve_latest_and_previous() -> None:
    store = Store(":memory:")
    a, b = _run(store, "A"), _run(store, "A")
    assert resolve_pair(store, "A", 0, 0) == (a, b)
    assert resolve_pair(store, None, a, b) == (a, b)


def test_errors() -> None:
    store = Store(":memory:")
    with pytest.raises(SentinelError, match="No completed audit"):
        resolve_pair(store, "A", 0, 0)
    a1 = _run(store, "A")
    with pytest.raises(SentinelError, match="only one audit"):
        resolve_pair(store, "A", 0, 0)
    a2 = _run(store, "A")
    b1 = _run(store, "B")
    failed = store.create_run("h", "A")
    store.fail_run(failed, "x")
    with pytest.raises(SentinelError, match="not found or not completed"):
        resolve_pair(store, None, a1, failed)
    with pytest.raises(SentinelError, match="not found or not completed"):
        resolve_pair(store, None, a1, 999)
    with pytest.raises(SentinelError, match="belong to different databases"):
        resolve_pair(store, None, a1, b1)
    with pytest.raises(SentinelError, match="different database"):
        resolve_pair(store, "A", a1, b1)
    with pytest.raises(SentinelError, match="pick two different runs"):
        resolve_pair(store, "A", a2, a2)
    with pytest.raises(SentinelError, match="older than run_b"):
        resolve_pair(store, "A", a2, a1)


def test_cli_surface_wording_and_mcp_default() -> None:
    store = Store(":memory:")
    with pytest.raises(SentinelError, match="Run sentinel audit first") as err:
        resolve_pair(store, "A", 0, 0, "cli")
    assert "run_audit" not in str(err.value)
    with pytest.raises(SentinelError, match="Call run_audit first"):
        resolve_pair(store, "A", 0, 0, "mcp")
    _run(store, "A")
    with pytest.raises(SentinelError, match="run sentinel audit again later to compare"):
        resolve_pair(store, "A", 0, 0, "cli")
    with pytest.raises(SentinelError, match="run run_audit again later to compare"):
        resolve_pair(store, "A", 0, 0, "mcp")
