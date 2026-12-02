from factories import col, hits, make_profile, objects, snap, table
from etl_fixtures import LAYERED, PENTAHO

from sentinel.etl import attach_etl, etl_only_snapshot
from sentinel.models import QuerySource


def db_with_tables():
    return snap(table("raw.oinv"), table("trusted.fatura", col("id", "int8")), table("refined.vendas"), table("refined.esquecida"))


def test_layer_rules_on_fixture() -> None:
    p = make_profile(LAYERED)
    s = attach_etl(db_with_tables(), p, PENTAHO)
    assert objects("ETL_LAYER_READ_DIRECTION", s, p) == {"etl:TRUSTED/HANA_TRUSTED_Fin.ktr#reads refined.vendas"}
    assert objects("ETL_JOB_ORDER", s, p) == {"etl:JOBS/CARGA.kjb#TRUSTED Fin before RAW Fin"}
    assert objects("ETL_MULTIPLE_WRITERS", s, p) == {"etl:table trusted.fatura"}
    assert objects("ETL_TARGET_MISSING", s, p) == set()
    assert objects("ETL_UNLOADED_TABLE", s, p) == {"refined.vendas", "refined.esquecida"}


def test_target_missing_and_required_columns() -> None:
    p = make_profile({**LAYERED, "etl": {"required_target_columns": ["dt_carga"]}})
    s = attach_etl(snap(table("raw.oinv"), table("trusted.outra")), p, PENTAHO)
    assert "etl:TRUSTED/HANA_TRUSTED_Fin.ktr#TRUSTED 1" in objects("ETL_TARGET_MISSING", s, p)
    s2 = attach_etl(db_with_tables(), p, PENTAHO)
    assert "etl:table trusted.fatura.dt_carga" in objects("ETL_TARGET_REQUIRED_COLUMN", s2, p)


def test_procedure_writes_count_as_loads() -> None:
    from dataclasses import replace

    base = replace(db_with_tables(), queries=(QuerySource("function", "refined.refresh", "TRUNCATE refined.esquecida; INSERT INTO refined.esquecida SELECT 1"),))
    p = make_profile(LAYERED)
    s = attach_etl(base, p, PENTAHO)
    assert "refined.esquecida" not in objects("ETL_UNLOADED_TABLE", s, p)


def test_etl_only_snapshot_skips_db_rules_with_note() -> None:
    p = make_profile(LAYERED)
    s = etl_only_snapshot(PENTAHO, p)
    assert any(n.startswith("ETL-only audit") for n in s.notes)
    assert objects("ETL_TARGET_MISSING", s, p) == set() and objects("ETL_UNLOADED_TABLE", s, p) == set()


def test_etl_sql_flows_into_qry_rules_without_ddl_noise() -> None:
    s = attach_etl(db_with_tables(), make_profile(LAYERED), PENTAHO)
    assert "etl:RAW/HANA_RAW_Fin.ktr#HANA 19" in objects("QRY_SELECT_STAR", s)
    assert not any(n.startswith("etl:") for n in objects("QRY_DESTRUCTIVE_DDL", s))


def test_folder_layer_mismatch_and_messages() -> None:
    p = make_profile({**LAYERED, "etl": {"folder_layers": {"trusted": "raw"}}})
    s = attach_etl(db_with_tables(), p, PENTAHO)
    found = {h.object_name: h.message for h in hits("ETL_LAYER_FOLDER_MISMATCH", s, p)}
    assert found["etl:TRUSTED/HANA_TRUSTED_Fin.ktr#TRUSTED 1"] == "file in raw folder writes trusted.fatura (trusted layer)"
    msg = hits("ETL_LAYER_READ_DIRECTION", s, p)[0].message
    assert msg == "trusted load reads refined.vendas (refined layer); allowed: raw, trusted"


def test_table_layer_no_db_fallback_is_case_insensitive() -> None:
    from sentinel.rules.etl import _table_layer

    p = make_profile(LAYERED)
    layer = _table_layer("RAW.OINV", snap(), p)
    assert layer is not None and layer.name == "raw"


def test_target_missing_skips_uncollected_and_ignored_schemas() -> None:
    from etl_fixtures import LAYERED  # noqa: F401
    from factories import etl_project, etl_unit, with_etl

    from sentinel.etl.model import EtlWrite

    u = etl_unit("u.ktr", writes=(EtlWrite("raw.gone", "insert", "w1"), EtlWrite("other.gone", "insert", "w2")))
    s = with_etl(snap(table("raw.oinv")), etl_project(u))
    assert objects("ETL_TARGET_MISSING", s) == {"etl:u.ktr#w1"}
    ign = make_profile({"ignore_schemas": ["raw"]})
    assert objects("ETL_TARGET_MISSING", s, ign) == set()


def test_kettle_variable_tables_are_skipped() -> None:
    from factories import etl_project, etl_unit, with_etl

    from sentinel.etl.model import EtlWrite

    w = (EtlWrite("raw.${TBL}", "insert", "w1"),)
    a, b = etl_unit("a.ktr", writes=w), etl_unit("b.ktr", writes=w)
    s = with_etl(snap(table("raw.oinv")), etl_project(a, b))
    assert objects("ETL_TARGET_MISSING", s) == set()
    assert objects("ETL_MULTIPLE_WRITERS", s) == set()
    assert objects("ETL_TARGET_REQUIRED_COLUMN", s) == set()
