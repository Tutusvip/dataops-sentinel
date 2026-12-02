import pytest

from sentinel.rules import REGISTRY
from sentinel.rules.base import is_plural, qi, qn, singular, to_snake
from sentinel.rules.reserved import RESERVED_WORDS


def _builtin() -> dict:
    return {i: s for i, s in REGISTRY.items() if s.check.__module__.startswith("sentinel.rules")}


def test_to_snake() -> None:
    assert to_snake("TbCliente") == "tb_cliente"
    assert to_snake("OrderID") == "order_id"
    assert to_snake("HTTPServer") == "http_server"
    assert to_snake("Nome Cliente") == "nome_cliente"
    assert to_snake("already_snake") == "already_snake"
    assert to_snake("!!!") == "renamed"


def test_qi_quotes_only_when_needed() -> None:
    assert qi("orders") == "orders"
    assert qi("TbCliente") == '"TbCliente"'
    assert qi("user") == '"user"'
    assert qi('a"b') == '"a""b"'
    assert qn("public", "TbCliente") == 'public."TbCliente"'


def test_singular_and_plural() -> None:
    assert singular("customers") == "customer"
    assert singular("categories") == "category"
    assert singular("addresses") == "address"
    assert singular("status") == "status"
    assert is_plural("orders")
    assert not is_plural("status")
    assert not is_plural("address")


def test_registry_ids_are_prefixed_by_their_category() -> None:
    assert REGISTRY
    for rule_id, spec in _builtin().items():
        assert rule_id == spec.id
        assert rule_id.startswith(spec.category.value + "_")
        assert 20 <= len(spec.rationale) <= 220


@pytest.mark.parametrize("word", sorted(RESERVED_WORDS))
def test_qi_quotes_reserved_words(word: str) -> None:
    assert qi(word) == f'"{word}"'


def test_all_phase1_builtin_rules_are_registered() -> None:
    counts = {cat: sum(1 for s in _builtin().values() if s.category.value == cat) for cat in ("NAM", "STR", "LAY", "QRY", "SEC", "OPS", "DAT", "ETL")}
    assert counts == {"NAM": 10, "STR": 13, "LAY": 4, "QRY": 9, "SEC": 2, "OPS": 2, "DAT": 6, "ETL": 23}
