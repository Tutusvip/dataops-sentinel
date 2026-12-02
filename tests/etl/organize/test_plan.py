import shutil
from pathlib import Path

from etl_fixtures import LAYERED, PENTAHO as ROOT
from factories import make_profile

from sentinel.etl.organize.plan import PlanItem, build_plan

PROFILE = make_profile(LAYERED)


def ktr(steps: str, hops: str = "", extra: str = "") -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n<transformation>\n  <info><name>t</name></info>\n'
        f"  <order>{hops}</order>\n{steps}\n{extra}</transformation>\n"
    )


def tinput(name: str, table: str = "t") -> str:
    return f"<step><name>{name}</name><type>TableInput</type><sql>SELECT * FROM {table}</sql></step>"


def hop(a: str, b: str) -> str:
    return f"<hop><from>{a}</from><to>{b}</to><enabled>Y</enabled></hop>"


def steps_of(plan):
    return [i for i in plan.items if i.kind == "step"]


def test_fixture_step_renames_are_planned() -> None:
    items = {(i.path, i.old): i for i in steps_of(build_plan(ROOT, PROFILE))}
    item = items[("RAW/HANA_RAW_Fin.ktr", "HANA 19")]
    assert item.new == "Ler sapdb.oinv"
    assert item.safe and item.skip_reason == ""
    assert item.references == ("hops: 1, error handling: 0",)
    assert items[("RAW/HANA_RAW_Fin.ktr", "RAW 1")].new == "Gravar raw.oinv"
    assert ("TRUSTED/HANA_TRUSTED_Fin.ktr", "TRUSTED 1") in items
    assert not any(i.path.startswith("OBSOLETO_x") for i in steps_of(build_plan(ROOT, PROFILE)))


def test_plan_is_deterministic_and_hash_tracks_changes(tmp_path: Path) -> None:
    root = tmp_path / "etl"
    shutil.copytree(ROOT, root)
    first, second = build_plan(root, PROFILE), build_plan(root, PROFILE)
    assert first == second and first.hash == second.hash
    assert len(first.hash) == 12 and int(first.hash, 16) >= 0
    target = root / "RAW" / "HANA_RAW_Fin.ktr"
    target.write_text(target.read_text(encoding="utf-8").replace("sap_hana", "sap_hana2"), encoding="utf-8")
    assert build_plan(root, PROFILE).hash == first.hash  # unrelated edit: same plan
    target.write_text(target.read_text(encoding="utf-8").replace("<sql>SELECT * FROM SAPDB.OINV", "<sql>SELECT * FROM SAPDB.OXXX"), encoding="utf-8")
    assert build_plan(root, PROFILE).hash != first.hash


def test_collisions_get_numeric_suffixes(tmp_path: Path) -> None:
    (tmp_path / "a.ktr").write_text(
        ktr(
            tinput("Table input 1") + tinput("Table input 2") + tinput("Ler t"),
            hop("Table input 1", "Ler t") + hop("Table input 2", "Ler t"),
        ),
        encoding="utf-8",
    )
    news = {i.old: i.new for i in steps_of(build_plan(tmp_path, PROFILE))}
    assert news == {"Table input 1": "Ler t (2)", "Table input 2": "Ler t (3)"}


def test_name_used_in_other_field_is_unsafe(tmp_path: Path) -> None:
    other = "<fields><field><name>Table input 1</name></field></fields>"
    (tmp_path / "a.ktr").write_text(ktr(tinput("Table input 1"), extra=other), encoding="utf-8")
    (item,) = steps_of(build_plan(tmp_path, PROFILE))
    assert not item.safe and item.skip_reason == "name also used in other step fields"


def test_duplicate_step_name_is_unsafe(tmp_path: Path) -> None:
    (tmp_path / "a.ktr").write_text(ktr(tinput("Table input 1") + tinput("Table input 1")), encoding="utf-8")
    items = steps_of(build_plan(tmp_path, PROFILE))
    assert items and all(not i.safe for i in items)


def test_error_and_send_to_references_count_as_known(tmp_path: Path) -> None:
    steps = tinput("Table input 1") + "<step><name>Dest</name><type>Dummy</type></step>"
    steps += "<step><name>Sw</name><type>FilterRows</type><send_true_to>Table input 1</send_true_to></step>"
    err = "<step_error_handling><error><source_step>Table input 1</source_step><target_step>Dest</target_step></error></step_error_handling>"
    (tmp_path / "a.ktr").write_text(ktr(steps, hop("Table input 1", "Dest"), err), encoding="utf-8")
    (item,) = steps_of(build_plan(tmp_path, PROFILE))
    assert item.safe and item.references == ("hops: 1, error handling: 2",)


def test_xml_escaped_name_is_unescaped_and_safe(tmp_path: Path) -> None:
    profile = make_profile({"etl": {"generic_step_patterns": ["^Passo"]}})
    steps = tinput("Passo &amp; 1") + "<step><name>Z</name><type>Dummy</type></step>"
    (tmp_path / "a.ktr").write_text(ktr(steps, hop("Passo &amp; 1", "Z")), encoding="utf-8")
    (item,) = steps_of(build_plan(tmp_path, profile))
    assert item.old == "Passo & 1" and item.safe and item.references[0].startswith("hops: 1")


def test_variable_in_suggestion_is_skipped(tmp_path: Path) -> None:
    (tmp_path / "a.ktr").write_text(ktr(tinput("Table input 1", "${SCHEMA}.t")), encoding="utf-8")
    assert not steps_of(build_plan(tmp_path, PROFILE))


def test_plan_item_is_frozen_and_defaults() -> None:
    item = PlanItem("step", "a.ktr", "x", "y", "why", (), True)
    assert item.skip_reason == ""
