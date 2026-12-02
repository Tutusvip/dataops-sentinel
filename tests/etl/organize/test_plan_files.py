import shutil
from pathlib import Path

import pytest
from etl_fixtures import LAYERED, PENTAHO as FIXTURES
from factories import make_profile

from sentinel.etl.organize.plan import build_plan

DIR = "${Internal.Entry.Current.Directory}"


@pytest.fixture
def root(tmp_path: Path) -> Path:
    target = tmp_path / "etl"
    shutil.copytree(FIXTURES, target)
    return target


def profile(**etl):
    return make_profile({**LAYERED, "etl": etl})


def job(entries: dict[str, str]) -> str:
    body = "".join(f"<entry><name>{n}</name><type>TRANS</type><filename>{f}</filename></entry>" for n, f in entries.items())
    return f'<?xml version="1.0" encoding="UTF-8"?>\n<job><name>J</name><entries><entry><name>Start</name><type>SPECIAL</type></entry>{body}</entries><hops/></job>\n'


def kind(plan, k):
    return [i for i in plan.items if i.kind == k]


def test_majority_casing_renames_the_minority_file(root: Path) -> None:
    (item,) = kind(build_plan(root, profile()), "file")
    assert (item.path, item.old, item.new) == ("TRUSTED/Hana_TRUSTED_Est.ktr", "Hana_TRUSTED_Est.ktr", "HANA_TRUSTED_Est.ktr")
    assert item.safe and item.references == ()


def test_tie_keeps_original(tmp_path: Path) -> None:
    (tmp_path / "A_x.sql").write_text("select 1")
    (tmp_path / "a_y.sql").write_text("select 1")
    assert not kind(build_plan(tmp_path, profile()), "file")


def test_collision_makes_item_unsafe() -> None:
    # two case-variants cannot coexist on a Windows disk, so exercise the planner on an in-memory project
    from sentinel.etl.model import EtlFile, EtlProject
    from sentinel.etl.organize.plan import _file_items, _Jobs

    names = ["T/A_x.ktr", "T/a_x.ktr", "T/A_y.ktr", "T/A_z.ktr", "T/b_y.ktr"]
    project = EtlProject("r", files=tuple(EtlFile(n, 1, False, "pentaho") for n in names))
    items = {i.path: i for i in _file_items(project, profile(), _Jobs(Path("r"), ()))}
    item = items["T/a_x.ktr"]
    assert item.new == "A_x.ktr" and not item.safe and "collides" in item.skip_reason


def test_pattern_mismatch_is_unsafe(root: Path) -> None:
    plan = build_plan(root, profile(file_name_pattern=r"[a-z_]+\.ktr"))
    (item,) = kind(plan, "file")
    assert not item.safe and item.skip_reason == "does not match etl.file_name_pattern; rename by hand"
    ok = build_plan(root, profile(file_name_pattern=r"[A-Za-z_]+\.ktr"))
    assert kind(ok, "file")[0].safe


def test_job_reference_is_listed(root: Path) -> None:
    (root / "JOBS" / "ESTOQUE.kjb").write_text(job({"Est": f"{DIR}/../TRUSTED/Hana_TRUSTED_Est.ktr", "Est2": f"{DIR}/../TRUSTED/Hana_TRUSTED_Est.ktr"}))
    (item,) = kind(build_plan(root, profile()), "file")
    assert item.references == ("JOBS/ESTOQUE.kjb#Est", "JOBS/ESTOQUE.kjb#Est2")
    assert item.safe


def test_relative_paths_only_with_flag(root: Path) -> None:
    assert not kind(build_plan(root, profile()), "path")
    items = {i.old: i for i in kind(build_plan(root, profile(), relative_paths=True), "path")}
    raw = items[r"C:\BI\ETL\RAW\HANA_RAW_Fin.ktr"]
    assert raw.path == "JOBS/CARGA.kjb" and raw.new == f"{DIR}/../RAW/HANA_RAW_Fin.ktr"
    assert raw.safe and raw.references == ("JOBS/CARGA.kjb#RAW Fin",)
    lost = items[r"C:\BI\ETL\REFINED\NAO_EXISTE.ktr"]
    assert not lost.safe and lost.skip_reason == "target outside the ETL folder"


def test_relative_path_in_same_folder(root: Path) -> None:
    (root / "JOBS" / "ESTOQUE.kjb").write_text(job({"A": "C:/x/JOBS/CARGA.kjb"}))
    items = [i for i in kind(build_plan(root, profile(), relative_paths=True), "path") if i.path == "JOBS/ESTOQUE.kjb"]
    assert [i.new for i in items] == [f"{DIR}/CARGA.kjb"]


def test_path_item_uses_the_renamed_file_and_leaves_no_file_reference(root: Path) -> None:
    (root / "JOBS" / "ESTOQUE.kjb").write_text(job({"Est": "C:/x/TRUSTED/Hana_TRUSTED_Est.ktr"}))
    plan = build_plan(root, profile(), relative_paths=True)
    (path_item,) = [i for i in kind(plan, "path") if i.path == "JOBS/ESTOQUE.kjb"]
    assert path_item.new == f"{DIR}/../TRUSTED/HANA_TRUSTED_Est.ktr"
    assert kind(plan, "file")[0].references == ()


def test_obsolete_folder_without_archive_dir_is_unsafe(root: Path) -> None:
    (item,) = kind(build_plan(root, profile()), "move")
    assert (item.path, item.old) == ("OBSOLETO_x", "OBSOLETO_x")
    assert not item.safe and item.skip_reason == "set etl.archive_dir to move obsolete folders"


def test_obsolete_folder_moves_to_archive_dir(root: Path) -> None:
    (item,) = kind(build_plan(root, profile(archive_dir="archive")), "move")
    assert item.safe and item.new == (root.parent / "archive" / "OBSOLETO_x").resolve().as_posix()


def test_move_unsafe_when_target_exists_or_inside_root(root: Path) -> None:
    (root.parent / "archive" / "OBSOLETO_x").mkdir(parents=True)
    (item,) = kind(build_plan(root, profile(archive_dir="archive")), "move")
    assert not item.safe and "exists" in item.skip_reason
    (inside,) = kind(build_plan(root, profile(archive_dir=str(root / "arch"))), "move")
    assert not inside.safe and "outside" in inside.skip_reason


def test_move_unsafe_when_an_active_job_references_it(root: Path) -> None:
    (root / "JOBS" / "ESTOQUE.kjb").write_text(job({"Old": f"{DIR}/../OBSOLETO_x/HANA_TRUSTED_Fin.ktr"}))
    (item,) = kind(build_plan(root, profile(archive_dir="archive")), "move")
    assert not item.safe and "referenced" in item.skip_reason
    assert item.references == ("JOBS/ESTOQUE.kjb#Old",)
