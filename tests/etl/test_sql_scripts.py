from etl_fixtures import LAYERED, SQL_ROOT as ROOT
from factories import make_profile

from sentinel.etl.scan import scan


def test_sql_script_ir() -> None:
    unit = scan(ROOT, make_profile(LAYERED)).unit("REFINED/carga_refined.sql")
    assert unit.kind == "sql_script" and unit.folder_layer == "refined"
    assert unit.description == "Recarrega refined.vendas a partir de trusted"
    assert [(w.table, w.mode) for w in unit.writes] == [("refined.vendas", "truncate_insert")]
    assert unit.reads == ("trusted.fatura",)
    assert [s.origin for s in unit.statements] == ["stmt 1", "stmt 2", "stmt 3"]


def test_bom_file_parses_and_unparseable_file_is_noted(tmp_path) -> None:
    (tmp_path / "bom.sql").write_bytes(b"\xef\xbb\xbf-- carga\nINSERT INTO trusted.t SELECT * FROM raw.t;\n")
    (tmp_path / "bad.sql").write_text("SELEC ((( FROM", encoding="utf-8")
    project = scan(tmp_path, make_profile(LAYERED))
    bom = project.unit("bom.sql")
    assert bom.description == "carga"
    assert [(w.table, w.mode) for w in bom.writes] == [("trusted.t", "insert")]
    assert bom.notes == ()
    assert project.unit("bad.sql").notes == ("parsed as raw text (sql unparseable)",)
    assert "bad.sql parsed as raw text (sql unparseable)" in project.notes
    assert not any(n.startswith("bom.sql") for n in project.notes)
