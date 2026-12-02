from __future__ import annotations

from dataclasses import replace

from etl_fixtures import DBT_SHOP
from factories import col, hits, make_profile, objects, snap, table

from sentinel.etl import attach_etl
from sentinel.etl.model import EtlProject, EtlUnit
from sentinel.etl.scan import scan

LAYERS = {
    "layers": [
        {"name": "raw", "schema": "raw_shop"},
        {"name": "staging", "schema": "staging", "reads_from": ["raw", "staging"]},
        {"name": "marts", "schema": "marts", "reads_from": ["staging", "marts"]},
    ]
}
STG = "models/staging/stg_orders.sql"
FCT = "models/marts/fct_orders.sql"
DIM = "models/marts/dim_customers.sql"


def project(target: str = "") -> EtlProject:
    return scan(DBT_SHOP, make_profile({**LAYERS, "etl": {"dbt_target_schema": target, "folder_layers": {"staging": "staging", "marts": "marts"}}}))


def test_files_routed_to_dbt_reader() -> None:
    by = {f.path: f.reader for f in project().files}
    assert by[STG] == by[FCT] == by[DIM] == "dbt" and by["dbt_project.yml"] is None


def test_targets_without_dbt_target_schema() -> None:
    p = project()
    assert p.unit(STG).name == "stg_orders" and p.unit(STG).defines == ("staging.stg_orders",)
    assert p.unit(FCT).writes[0].table == "fct_orders"
    assert p.unit(DIM).writes[0].table == "dim_customer" and p.unit(DIM).name == "dim_customer"


def test_targets_with_dbt_target_schema() -> None:
    p = project("analytics")
    assert p.unit(STG).defines == ("analytics_staging.stg_orders",)
    assert p.unit(FCT).writes[0].table == "analytics.fct_orders"
    assert p.unit(FCT).reads == ("analytics_staging.stg_orders", "raw_shop.customers")
    assert not any("schema assumed" in n for n in p.notes)


def test_reads_writes_and_modes() -> None:
    p = project()
    stg, fct, dim = p.unit(STG), p.unit(FCT), p.unit(DIM)
    assert stg.kind == "dbt_model" and stg.reads == ("raw_shop.orders",) and stg.writes == ()
    assert [(w.table, w.mode) for w in fct.writes] == [("fct_orders", "merge")]
    assert fct.reads == ("raw_shop.customers", "staging.stg_orders")  # {{ this }} is its own target, not a read
    assert [(w.table, w.mode) for w in dim.writes] == [("dim_customer", "truncate_insert")]
    assert fct.description == "Order facts, one row per order" and stg.description == ""
    assert fct.folder_layer == "marts" and stg.folder_layer == "staging"


def test_statement_is_replaced_sql_without_jinja() -> None:
    st = project().unit(FCT).statements[0]
    assert (st.origin, st.role) == ("model", "source")
    assert "{{" not in st.sql and "{%" not in st.sql and "{#" not in st.sql
    assert "staging.stg_orders" in st.sql and "raw_shop.customers" in st.sql and "NULL as x" in st.sql


def test_notes_once_per_project() -> None:
    notes = project().notes
    assert notes.count("models/staging/stg_orders.sql schema assumed 'staging' (set etl.dbt_target_schema for dbt's <target>_staging naming)") == 1
    assert sum("schema assumed" in n for n in notes) == 1
    assert "models/marts/fct_orders.sql jinja control flow stripped" in notes
    assert not any("stg_orders.sql jinja" in n for n in notes)


def test_json_roundtrip_with_defines_and_old_snapshots() -> None:
    p = project()
    assert EtlProject.from_dict(p.to_dict()) == p
    d = p.to_dict()
    for u in d["units"]:
        u.pop("defines")
    assert all(u.defines == () for u in EtlProject.from_dict(d).units)


def db():
    return snap(table("raw_shop.orders"), table("raw_shop.customers"), table("staging.stg_orders", col("id", "int8")), table("marts.fct_orders"), table("marts.dim_customer"), table("marts.orphan"))


def test_unloaded_table_counts_dbt_view_as_defined() -> None:
    p = make_profile({**LAYERS, "etl": {"folder_layers": {"staging": "staging", "marts": "marts"}}})
    s = attach_etl(db(), p, DBT_SHOP)
    assert objects("ETL_UNLOADED_TABLE", s, p) == {"marts.orphan"}  # stg_orders is only defined (view), still not flagged


def test_view_defined_by_dbt_but_catalog_has_it_as_table() -> None:
    p = make_profile(LAYERS)
    only_staging = snap(table("staging.stg_orders"))
    s = attach_etl(only_staging, p, DBT_SHOP)
    assert objects("ETL_UNLOADED_TABLE", s, p) == set()
    stripped = replace(s, etl=replace(s.etl, units=tuple(replace(u, defines=()) for u in s.etl.units)))
    assert objects("ETL_UNLOADED_TABLE", stripped, p) == {"staging.stg_orders"}


def test_layer_rules_on_dbt_project() -> None:
    p = make_profile({**LAYERS, "etl": {"folder_layers": {"staging": "staging", "marts": "marts"}}})
    s = attach_etl(db(), p, DBT_SHOP)
    assert objects("ETL_LAYER_READ_DIRECTION", s, p) == {f"etl:{FCT}#reads raw_shop.customers", f"etl:{DIM}#reads raw_shop.customers"}
    assert objects("ETL_TARGET_MISSING", s, p) == set()


def test_full_reload_skips_dbt_and_description_applies() -> None:
    p = make_profile(LAYERS)
    s = attach_etl(db(), p, DBT_SHOP)
    assert objects("ETL_FULL_RELOAD", s, p) == set()
    assert objects("ETL_MISSING_DESCRIPTION", s, p) == {f"etl:{STG}", f"etl:{DIM}"}


def test_unit_type_is_unit() -> None:
    assert isinstance(project().unit(STG), EtlUnit)
    assert hits("ETL_FULL_RELOAD", attach_etl(db(), make_profile(LAYERS), DBT_SHOP), make_profile(LAYERS)) == []
