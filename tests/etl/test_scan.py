from etl_fixtures import LAYERED, PENTAHO as ROOT
from factories import make_profile

from sentinel.etl.scan import scan


def test_exclude_patterns() -> None:
    p = scan(ROOT, make_profile({**LAYERED, "etl": {"exclude": ["RAW/*"]}}))
    assert p.files and not any(f.path.startswith("RAW/") for f in p.files)


def test_explicit_folder_layers() -> None:
    p = scan(ROOT, make_profile({**LAYERED, "etl": {"folder_layers": {"TRUSTED": "refined"}}}))
    assert p.unit("TRUSTED/HANA_TRUSTED_Fin.ktr").folder_layer == "refined"


def test_double_star_exclude_matches_root(tmp_path) -> None:
    (tmp_path / "x.bak").write_text("a")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "y.bak").write_text("a")
    (tmp_path / "keep.sql").write_text("SELECT 1")
    p = scan(tmp_path, make_profile({"etl": {"exclude": ["**/*.bak"]}}))
    assert {f.path for f in p.files} == {"keep.sql"}


def test_missing_folder_message_says_what_to_do(tmp_path) -> None:
    import pytest

    from sentinel.errors import SentinelError

    with pytest.raises(SentinelError, match="check etl.root in sentinel.yaml or the FOLDER argument"):
        scan(tmp_path / "nope", make_profile({}))


def test_job_reference_resolves_relative_to_its_folder(tmp_path) -> None:
    (tmp_path / "JOBS").mkdir()
    (tmp_path / "JOBS" / "y.ktr").write_text("<transformation/>")
    from sentinel.etl.scan import _resolve

    known = {"JOBS/x.kjb", "JOBS/y.ktr"}
    assert _resolve("y.ktr", "JOBS/x.kjb", known) == "JOBS/y.ktr"
    assert _resolve("../../y.ktr", "JOBS/x.kjb", known) is None
    assert _resolve("JOBS/y.ktr", "other/x.kjb", known) == "JOBS/y.ktr"
