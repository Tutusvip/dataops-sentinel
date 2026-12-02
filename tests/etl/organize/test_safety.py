"""Regression tests from the ETL C final review (C1, I1-I3, M1-M5)."""

import dataclasses
import os
import shutil
import sys
from datetime import datetime
from pathlib import Path

import pytest
from etl_fixtures import LAYERED, PENTAHO as FIXTURES
from factories import make_profile
from typer.testing import CliRunner

from sentinel import cli
from sentinel.errors import SentinelError
from sentinel.etl.organize import apply as apply_mod
from sentinel.etl.organize import plan as plan_mod
from sentinel.etl.organize.apply import _Journal, _rename_file, _verify, apply_plan
from sentinel.etl.organize.plan import RenamePlan, build_plan
from sentinel.etl.scan import scan

NOW = datetime(2026, 10, 7, 12, 0, 0)
D = "${Internal.Entry.Current.Directory}"
PROFILE = make_profile({**LAYERED, "etl": {}})
EMPTY_KTR = '<?xml version="1.0" encoding="UTF-8"?>\n<transformation><info><name>x</name></info></transformation>\n'


def profile(**etl):
    return make_profile({**LAYERED, "etl": etl})


def snapshot(root: Path) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}


def fixture_root(tmp_path: Path) -> Path:
    target = tmp_path / "etl"
    shutil.copytree(FIXTURES, target)
    return target


def files_of(plan, kind):
    return {i.path: i for i in plan.items if i.kind == kind}


# C1: two job entries with the same name - only the referencing entry is edited
def test_duplicate_entry_names_edit_only_the_referencing_entry(tmp_path: Path) -> None:
    r = tmp_path / "etl"
    r.mkdir()
    for n in ["STG_a.ktr", "STG_b.ktr", "Stg_c.ktr", "Other.ktr"]:
        (r / n).write_text(EMPTY_KTR)
    job = (
        '<?xml version="1.0" encoding="UTF-8"?>\n<job><name>J</name><entries>'
        f"<entry><name>Run</name><type>TRANS</type><filename>{D}/Stg_c.ktr</filename></entry>"
        f"<entry><name>Run</name><type>TRANS</type><filename>{D}/Other.ktr</filename></entry>"
        "</entries><hops/></job>\n"
    )
    (r / "J.kjb").write_text(job)
    plan = build_plan(r, PROFILE)
    item = files_of(plan, "file")["Stg_c.ktr"]
    assert item.safe and item.count == 1
    apply_plan(r, plan, plan.hash, PROFILE, now=NOW)
    assert (r / "J.kjb").read_text() == job.replace("/Stg_c.ktr", "/STG_c.ktr")
    assert "STG_c.ktr" in os.listdir(r) and "Other.ktr" in os.listdir(r)


def test_unlocatable_entries_make_file_rename_unsafe(tmp_path: Path) -> None:
    r = tmp_path / "etl"
    r.mkdir()
    for n in ["STG_a.ktr", "STG_b.ktr", "Stg_c.ktr"]:
        (r / n).write_text(EMPTY_KTR)
    (r / "J.kjb").write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n<job><name>J</name><!-- <entry> --><entries>'
        f"<entry><name>Run</name><type>TRANS</type><filename>{D}/Stg_c.ktr</filename></entry>"
        "</entries><hops/></job>\n"
    )
    item = files_of(build_plan(r, PROFILE), "file")["Stg_c.ktr"]
    assert not item.safe and "located" in item.skip_reason


def test_verify_checks_every_entry_target(tmp_path: Path) -> None:
    root = fixture_root(tmp_path)
    before = scan(root, PROFILE)
    carga = root / "JOBS" / "CARGA.kjb"
    carga.write_text(carga.read_text().replace(f"{D}/../TRUSTED/HANA_TRUSTED_Fin.ktr", f"{D}/../TRUSTED/Hana_TRUSTED_Est.ktr"))
    with pytest.raises(SentinelError, match="entry"):
        _verify(root, PROFILE, before, {}, [])


# I1: file renames referenced outside job-entry <filename> elements are unsafe
def test_file_rename_unsafe_when_referenced_outside_job_entries(tmp_path: Path) -> None:
    r = tmp_path / "etl"
    r.mkdir()
    head = '<?xml version="1.0" encoding="UTF-8"?>\n<transformation><info><name>x</name></info>'
    (r / "STG_a.ktr").write_text(head + f"<step><name>Map</name><type>Mapping</type><filename>{D}/Stg_d.ktr</filename></step></transformation>\n")
    for n in ["STG_b.ktr", "STG_c.ktr", "Stg_d.ktr"]:
        (r / n).write_text(EMPTY_KTR)
    (r / "STG_e.sql").write_text("select 1")
    (r / "Stg_f.sql").write_text("select 1")
    (r / "J.kjb").write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n<job><name>J</name><entries><entry><name>S</name><type>SQL</type>'
        f"<sqlfromfile>Y</sqlfromfile><sqlfilename>{D}/Stg_f.sql</sqlfilename></entry></entries><hops/></job>\n"
    )
    before = snapshot(r)
    plan = build_plan(r, PROFILE)
    items = files_of(plan, "file")
    assert not items["Stg_d.ktr"].safe
    assert items["Stg_d.ktr"].skip_reason == "referenced from STG_a.ktr outside job entries; rename by hand"
    assert not items["Stg_f.sql"].safe
    assert items["Stg_f.sql"].skip_reason == "referenced from J.kjb outside job entries; rename by hand"
    apply_plan(r, plan, plan.hash, PROFILE, now=NOW)
    assert snapshot(r) == before


# I2: folder moves never copy-and-delete
def test_move_failure_leaves_nothing_partial(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    src = tmp_path / "etl" / "old"
    src.mkdir(parents=True)
    for i in range(3):
        (src / f"f{i}.ktr").write_text("x")
    dst = tmp_path / "arch" / "deep" / "old"

    def denied(a, b):
        raise PermissionError(13, "in use")

    monkeypatch.setattr(apply_mod.os, "rename", denied)
    j = _Journal()
    with pytest.raises(SentinelError, match=r"could not move old \(in use\); close Spoon or files in it, or move it by hand"):
        j.move(src, dst)
    assert sorted(os.listdir(src)) == ["f0.ktr", "f1.ktr", "f2.ktr"]
    assert not (tmp_path / "arch").exists()
    assert j.rollback() == []


@pytest.mark.skipif(sys.platform != "win32", reason="open files block renames only on Windows")
def test_move_with_open_file_is_refused_whole(tmp_path: Path) -> None:
    src = tmp_path / "etl" / "old"
    src.mkdir(parents=True)
    for i in range(3):
        (src / f"f{i}.ktr").write_text("x")
    dst = tmp_path / "arch" / "old"
    j = _Journal()
    with open(src / "f2.ktr"):
        with pytest.raises(SentinelError, match="could not move old"):
            j.move(src, dst)
    assert j.rollback() == []
    assert sorted(os.listdir(src)) == ["f0.ktr", "f1.ktr", "f2.ktr"] and not dst.exists()


def test_move_unsafe_when_archive_on_another_drive(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = fixture_root(tmp_path)
    monkeypatch.setattr(plan_mod, "_same_device", lambda a, b: False)
    (item,) = files_of(build_plan(root, profile(archive_dir="archive")), "move").values()
    assert not item.safe and "another drive" in item.skip_reason


# I3: obsolete folder still mentioned by an active file
def test_move_unsafe_when_an_active_file_mentions_a_file_inside(tmp_path: Path) -> None:
    root = fixture_root(tmp_path)
    (root / "RAW" / "HANA_RAW_Map.ktr").write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n<transformation><info><name>m</name></info>'
        f"<step><name>Map</name><type>Mapping</type><filename>{D}\\..\\obsoleto_X\\HANA_TRUSTED_Fin.ktr</filename></step></transformation>\n"
    )
    (item,) = files_of(build_plan(root, profile(archive_dir="archive")), "move").values()
    assert not item.safe and item.skip_reason == "a file inside is referenced from RAW/HANA_RAW_Map.ktr; move it by hand"


# M1: replacement counts are part of the plan
def test_count_is_hashed_and_enforced(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = fixture_root(tmp_path)
    plan = build_plan(root, PROFILE)
    step = next(i for i in plan.items if i.kind == "step" and i.safe)
    assert step.count == 2  # <name> + one hop endpoint
    bad = RenamePlan(plan.root, tuple(dataclasses.replace(i, count=i.count + 1) if i is step else i for i in plan.items))
    assert bad.hash != plan.hash
    monkeypatch.setattr(apply_mod, "build_plan", lambda *a, **k: bad)
    before = snapshot(root)
    with pytest.raises(SentinelError, match="rolled back .*expected 3"):
        apply_plan(root, bad, bad.hash, PROFILE, now=NOW)
    assert snapshot(root) == before


# M2: case-only rename never overwrites
def test_case_only_rename_refuses_when_target_appears(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    src, dst = tmp_path / "a_x.ktr", tmp_path / "A_x.ktr"
    src.write_text("mine")
    j = _Journal()
    real = j.rename

    def rename_then_intrude(a, b):
        real(a, b)
        if Path(b).name.endswith(apply_mod.TMP_SUFFIX):
            dst.write_text("intruder")

    monkeypatch.setattr(j, "rename", rename_then_intrude)
    with pytest.raises(SentinelError, match="already exists"):
        _rename_file(j, src, dst)
    dst.unlink()
    assert j.rollback() == []
    assert os.listdir(tmp_path) == ["a_x.ktr"] and src.read_text() == "mine"


def test_rename_refuses_existing_different_target(tmp_path: Path) -> None:
    (tmp_path / "a.ktr").write_text("a")
    (tmp_path / "b.ktr").write_text("b")
    with pytest.raises(SentinelError, match="already exists"):
        _rename_file(_Journal(), tmp_path / "a.ktr", tmp_path / "b.ktr")


# M3: the apply hint quotes the root and stays ASCII
def test_cli_apply_hint_quotes_root(tmp_path: Path) -> None:
    root = tmp_path / "my étl"
    shutil.copytree(FIXTURES, root)
    cfg = tmp_path / "sentinel.yaml"
    cfg.write_text(f"store_path: {(tmp_path / 's.db').as_posix()}\nreport_dir: {(tmp_path / 'r').as_posix()}\n")
    result = CliRunner().invoke(cli.app, ["etl", "organize", str(root), "-c", str(cfg)])
    assert result.exit_code == 0, result.output
    assert result.output.isascii()
    assert 'apply with: sentinel etl organize "' in result.output and 'my ?tl" --apply --plan-hash ' in result.output


# M4: step names mentioned by another active file are not renamed
def test_step_rename_unsafe_when_mentioned_in_another_file(tmp_path: Path) -> None:
    root = fixture_root(tmp_path)
    (root / "RAW" / "HANA_RAW_Other.ktr").write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n<transformation><info><name>o</name></info>'
        "<step><name>Ler x</name><type>Dummy</type><description>HANA 19</description></step></transformation>\n"
    )
    items = {(i.path, i.old): i for i in build_plan(root, PROFILE).items if i.kind == "step"}
    item = items[("RAW/HANA_RAW_Fin.ktr", "HANA 19")]
    assert not item.safe and item.skip_reason == "referenced from another file"


def test_same_named_step_in_another_file_does_not_block(tmp_path: Path) -> None:
    root = fixture_root(tmp_path)  # TRUSTED/HANA_TRUSTED_Fin.ktr has its own step "RAW 1" with a hop
    items = {(i.path, i.old): i for i in build_plan(root, PROFILE).items if i.kind == "step"}
    assert items[("RAW/HANA_RAW_Fin.ktr", "RAW 1")].safe


def test_cross_file_metadata_injection_reference_blocks(tmp_path: Path) -> None:
    root = fixture_root(tmp_path)
    (root / "RAW" / "HANA_RAW_Inject.ktr").write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n<transformation><info><name>i</name></info>'
        "<step><name>Inject</name><type>MetaInject</type><mappings><mapping>"
        "<target_step_name>RAW 1</target_step_name><target_attribute_key>TABLE</target_attribute_key>"
        "</mapping></mappings></step></transformation>\n"
    )
    items = {(i.path, i.old): i for i in build_plan(root, PROFILE).items if i.kind == "step"}
    item = items[("RAW/HANA_RAW_Fin.ktr", "RAW 1")]
    assert not item.safe and item.skip_reason == "referenced from another file"


# M5: a drive root is refused before anything is scanned
def test_drive_root_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def never(*a, **k):
        raise AssertionError("scanned a drive root")

    monkeypatch.setattr(plan_mod, "scan", never)
    with pytest.raises(SentinelError, match="drive root"):
        build_plan(Path(tmp_path.anchor), PROFILE)
