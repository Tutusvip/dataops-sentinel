"""PII detection helpers. They only classify; callers must never keep the inspected value."""

from __future__ import annotations

import re

MAX_SCAN = 4096  # values are truncated before scanning to bound regex work
EMAIL = re.compile(r"[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9-]{1,63}(?:\.[A-Za-z0-9-]{1,63}){0,8}\.[A-Za-z]{2,24}")
CPF = re.compile(r"(?<!\d)(\d{3})\.?(\d{3})\.?(\d{3})-?(\d{2})(?!\d)")
CPF_FORMATTED = re.compile(r"\d{3}\.\d{3}\.\d{3}-\d{2}")
CARD = re.compile(r"(?<!\d)(?:\d[ -]?){12,18}\d(?!\d)")


def valid_cpf(digits: str) -> bool:
    if len(digits) != 11 or not digits.isdigit() or len(set(digits)) == 1:
        return False
    for length in (9, 10):
        total = sum(int(d) * w for d, w in zip(digits[:length], range(length + 1, 1, -1), strict=True))
        if (total * 10) % 11 % 10 != int(digits[length]):
            return False
    return True


def luhn_ok(digits: str) -> bool:
    if not digits.isdigit():
        return False
    total = 0
    for i, ch in enumerate(reversed(digits)):
        n = int(ch)
        if i % 2 == 1:
            n *= 2
            if n > 9:
                n -= 9
        total += n
    return total % 10 == 0


def classify_strength(value: str) -> tuple[set[str], set[str]]:
    """Return (strong, weak) kinds. Strong = formatted/unambiguous; weak = bare digit runs that may be ids."""
    strong: set[str] = set()
    weak: set[str] = set()
    if not value:
        return strong, weak
    value = value[:MAX_SCAN]
    if EMAIL.search(value):
        strong.add("email")
    for m in CPF.finditer(value):
        if valid_cpf("".join(m.groups())):
            (strong if CPF_FORMATTED.fullmatch(m.group()) else weak).add("cpf")
    for m in CARD.finditer(value):
        digits = re.sub(r"\D", "", m.group())
        if not (13 <= len(digits) <= 19) or digits[0] not in "23456" or len(set(digits)) == 1 or not luhn_ok(digits):
            continue
        groups = re.split(r"[ -]", m.group())
        grouped = len(groups) > 1 and len(groups[0]) == 4 and all(len(g) <= 6 for g in groups)
        (strong if grouped else weak).add("card")
    return strong, weak - strong


def classify(value: str) -> set[str]:
    strong, weak = classify_strength(value)
    return strong | weak
