from etl_fixtures import LAYERED, PENTAHO as ROOT
from factories import make_profile

from sentinel.etl.scan import scan


def project():
    return scan(ROOT, make_profile(LAYERED))


def test_transformation_ir() -> None:
    unit = project().unit("TRUSTED/HANA_TRUSTED_Fin.ktr")
    assert unit.kind == "pentaho_transformation" and unit.folder_layer == "trusted"
    assert unit.description == "Promove raw para trusted"
    steps = {s.name: s for s in unit.steps}
    assert steps["TRUSTED 1"].option("specify_fields") == "N" and steps["TRUSTED 1"].option("commit") == "100"
    assert steps["Lixo"].connected is False and steps["REFRESH"].connected is True and steps["Descartar"].connected is True
    assert unit.reads == ("raw.oinv", "refined.vendas")
    assert [(w.table, w.mode, w.origin) for w in unit.writes] == [("trusted.fatura", "truncate_insert", "TRUSTED 1")]
    assert [(s.role, s.origin) for s in unit.statements] == [("source", "RAW 1"), ("source", "Lixo"), ("exec", "REFRESH")]
    [conn] = unit.connections
    assert conn.has_stored_password is True and conn.uses_variables is False
    assert unit.disabled_hops == (("MAP", "Descartar"),)


def test_passwords_never_stored() -> None:
    from sentinel.models import Snapshot

    blob = Snapshot("db", etl=project()).to_json()
    assert "Encrypted" not in blob and "2be98" not in blob


def test_job_ir_and_reference_resolution() -> None:
    job = project().job("JOBS/CARGA.kjb")
    entries = {e.name: e for e in job.entries}
    assert entries["RAW Fin"].resolved_path == "RAW/HANA_RAW_Fin.ktr"
    assert entries["TRUSTED Fin"].resolved_path == "TRUSTED/HANA_TRUSTED_Fin.ktr"
    assert entries["Sumiu"].resolved_path is None
    assert entries["Start"].type == "start"
    assert [h.condition for h in job.hops] == ["always", "success", "success"]
    assert job.has_logging is False


def test_obsolete_unsafe_and_broken_files() -> None:
    p = project()
    obsolete = {f.path for f in p.files if f.obsolete}
    assert obsolete == {"OBSOLETO_x/HANA_TRUSTED_Fin.ktr"}
    assert p.unit("OBSOLETO_x/HANA_TRUSTED_Fin.ktr") is None
    assert "evil.ktr skipped (UnsafeXml)" in p.notes
    assert any(n.startswith("broken.ktr skipped (") for n in p.notes)


def test_missing_root_is_instructive() -> None:
    import pytest

    from sentinel.errors import SentinelError

    with pytest.raises(SentinelError, match="ETL folder not found"):
        scan(ROOT / "nope", make_profile())


def test_utf16_doctype_rejected_and_bad_encoding_isolated(tmp_path) -> None:
    p = project()
    assert "evil_utf16.ktr skipped (UnsafeXml)" in p.notes and p.unit("evil_utf16.ktr") is None
    (tmp_path / "bogus.ktr").write_bytes(b'<?xml version="1.0" encoding="x-bogus"?><transformation/>')
    (tmp_path / "ok.ktr").write_text("<transformation><info><name>ok</name></info></transformation>")
    q = scan(tmp_path, make_profile())
    assert q.unit("ok.ktr") is not None
    assert any(n.startswith("bogus.ktr skipped (") for n in q.notes)


def test_stored_password_variable_is_not_stored(tmp_path) -> None:
    (tmp_path / "a.ktr").write_text(
        "<transformation><connection><name>c</name><server>h</server><password>${PW}</password></connection>"
        "<connection><name>d</name><server>h</server><password>Encrypted 1</password></connection></transformation>"
    )
    unit = scan(tmp_path, make_profile()).unit("a.ktr")
    assert [c.has_stored_password for c in unit.connections] == [False, True]


def test_relative_references_do_not_use_suffix_fallback() -> None:
    from sentinel.etl.scan import _resolve

    known = {"RAW/HANA_RAW_Fin.ktr", "TRUSTED/X.ktr", "JOBS/J.kjb", "J.kjb"}
    d = "${Internal.Entry.Current.Directory}"
    assert _resolve(f"{d}/RAW/HANA_RAW_Fin.ktr", "JOBS/J.kjb", known) is None
    assert _resolve(f"{d}/../RAW/hana_raw_fin.ktr", "JOBS/J.kjb", known) == "RAW/HANA_RAW_Fin.ktr"
    assert _resolve(f"{d}/../../TRUSTED/X.ktr", "J.kjb", known) is None
    assert _resolve(r"C:\a\TRUSTED\X.ktr", "J.kjb", known) == "TRUSTED/X.ktr"
    assert _resolve("${OTHER}/TRUSTED/X.ktr", "J.kjb", known) == "TRUSTED/X.ktr"
    assert _resolve("C:/a/x.ktr", "J.kjb", {"a/x.ktr", "A/X.ktr"}) is None


def test_mapped_folder_wins_over_layer_name() -> None:
    from sentinel.etl.scan import _folder_layer

    profile = make_profile({**LAYERED, "etl": {"folder_layers": {"TRUSTED": "refined"}}})
    assert _folder_layer("TRUSTED/raw/X.ktr", profile) == "refined"
    assert _folder_layer("a/raw/X.ktr", profile) == "raw"


def test_exclude_is_case_insensitive() -> None:
    p = scan(ROOT, make_profile({**LAYERED, "etl": {"exclude": ["raw/*"]}}))
    assert not any(f.path.startswith("RAW/") for f in p.files)
