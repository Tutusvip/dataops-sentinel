import hashlib
from pathlib import Path

from etl_fixtures import LAYERED, PENTAHO
from factories import make_profile, snap, table

from sentinel.etl import attach_etl, etl_target


def test_attach_without_root_returns_snapshot_unchanged() -> None:
    s = snap(table("raw.a"))
    assert attach_etl(s, make_profile(LAYERED)) is s


def test_attach_uses_profile_root_and_merges_notes_and_queries() -> None:
    p = make_profile({**LAYERED, "etl": {"root": str(PENTAHO)}})
    s = attach_etl(snap(table("raw.a")), p)
    assert s.etl is not None and s.etl.units
    assert any(q.kind == "etl" and q.name.startswith("etl:RAW/HANA_RAW_Fin.ktr#") for q in s.queries)
    assert any("broken.ktr" in n for n in s.notes)


def test_etl_target_is_stable_hash() -> None:
    expected = hashlib.sha256(("etl:" + str(Path(PENTAHO).resolve()).lower()).encode()).hexdigest()[:16]
    assert etl_target(PENTAHO) == expected


def test_attach_is_idempotent_when_etl_already_set() -> None:
    p = make_profile({**LAYERED, "etl": {"root": str(PENTAHO)}})
    once = attach_etl(snap(table("raw.a")), p)
    assert attach_etl(once, p) is once
    assert len(once.queries) == len(attach_etl(once, p).queries)
