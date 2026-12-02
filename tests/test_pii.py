import time

from sentinel.collectors.pii import classify, luhn_ok, valid_cpf


def test_cpf_validation() -> None:
    assert valid_cpf("52998224725")
    assert not valid_cpf("52998224724")
    assert not valid_cpf("11111111111")


def test_luhn() -> None:
    assert luhn_ok("4111111111111111")
    assert not luhn_ok("4111111111111112")


def test_classify() -> None:
    assert classify("contato: joao.silva@example.com") == {"email"}
    assert classify("cpf 529.982.247-25") == {"cpf"}
    assert classify("card 4111 1111 1111 1111") == {"card"}
    assert classify("pedido 12345678901") == set()
    assert classify("") == set()


def test_classify_is_bounded_and_strength() -> None:
    from sentinel.collectors.pii import classify_strength

    t = time.perf_counter()
    classify("a" * 20000 + "@" + "a." * 20000)
    assert time.perf_counter() - t < 0.5
    assert classify_strength("529.982.247-25") == ({"cpf"}, set())
    assert classify_strength("52998224725") == (set(), {"cpf"})
    assert classify("0000000000000") == set()
