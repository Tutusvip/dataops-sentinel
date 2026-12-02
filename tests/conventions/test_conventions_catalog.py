"""Catalog engine: synthetic snapshot, no database."""

from __future__ import annotations

from typing import Any

from sentinel.conventions.catalog import AspectResult, Catalog, build_catalog, name_style
from sentinel.etl.model import EtlConnection, EtlProject, EtlStep, EtlUnit, EtlWrite
from sentinel.models import Snapshot
from sentinel.profile.schema import Profile
from factories import col, make_profile, snap, table, view

CONCEPTS = {
    "data": {"prefix": "dt_", "alternatives": ["data_", "date_"], "types": ["date", "timestamp", "timestamptz"]},
    "valor": {"prefix": "vl_", "alternatives": ["valor_", "vlr_"], "types": ["numeric"]},
    "identificador": {"prefix": "id_", "alternatives": []},
    "codigo": {"prefix": "cd_", "alternatives": ["codigo_", "cod_"]},
    "status": {"prefix": "st_", "alternatives": ["status_"]},
    "quantidade": {"prefix": "qt_", "alternatives": ["qtd_"], "types": ["numeric", "integer"]},
}
WORDS = {
    "dt_": ["data", "dat", "date", "dt"],
    "vl_": ["valor", "vlr", "value", "vl"],
    "id_": ["id", "codigo", "cod"],
    "cd_": ["codigo", "cod"],
    "vw_": ["view", "vw"],
}


def profile(**conventions: Any) -> Profile:
    conv = {
        "applies_to_layers": ["trusted", "refined"],
        "view_prefix": "vw_",
        "concepts": CONCEPTS,
        "redundant_words": WORDS,
        **conventions,
    }
    return make_profile(
        {
            "layers": [
                {"name": "raw", "schema": "raw"},
                {"name": "trusted", "schema": "trusted"},
                {"name": "refined", "schema": "refined"},
            ],
            "conventions": conv,
            "sources": [
                {"name": "erp", "connections": ["erp_hana"]},
                {"name": "crm", "tables": ["raw.account", "raw.*__c"]},
            ],
        }
    )


def etl_unit(write: str = "raw.ocrd") -> EtlUnit:
    return EtlUnit(
        path="RAW/raw_Clientes.ktr",
        kind="pentaho",
        name="raw_Clientes",
        description="",
        folder_layer="raw",
        steps=(
            EtlStep("Ler OCRD", "TableInput", True, True, (("connection", "ERP_HANA"), ("sql", "select 1"))),
            EtlStep("Table output", "TableOutput", True, True),
        ),
        connections=(EtlConnection("ERP_HANA", "POSTGRESQL", "h", "d", False, False),),
        writes=(EtlWrite(write, "insert", "Table output"),),
    )


def with_etl(s: Snapshot, unit: EtlUnit) -> Snapshot:
    return Snapshot(**{**s.__dict__, "etl": EtlProject(root="x", units=(unit,))})


def full_snapshot() -> Snapshot:
    s = snap(
        table("raw.ocrd", col("CardCode"), col("CardName"), col("u_regiao"), pk=()),
        table("raw.account", col("Name__c"), col("clientenomecompleto"), pk=()),
        table("raw.guia_cargas", col("dados"), pk=()),
        table(
            "trusted.clientes",
            col("id_cliente", "int8"),
            col("dt_criacao", "date"),
            col("dt_data_entrega", "timestamp"),
            col("data_pedido", "date"),
            col("vl_valor_frete", "numeric"),
            col("valor_total", "numeric"),
            col("status_x"),
            col("st_ativo"),
            col("id_carga_id", "int8"),
            col("id_id", "int8"),
            col("cd_codigo_deposito"),
            col("dt_expedicao", "int4"),
            pk=(),
        ),
        table("trusted.pedidos", col("dt_dataentrega", "date"), col("dt_dataentregaprevista", "date"), pk=()),
        view("trusted.vw_vendas", col("id_venda", "int8"), col("vl_total", "numeric")),
        view("trusted.vw_view_vendas", col("id_venda", "int8")),
        view("trusted.v_estoque", col("qt_item", "numeric")),
        view("trusted.estoque_atual", col("qt_item", "text")),
        table("refined.fato_vendas", col("id_venda", "int8"), col("dt_venda", "date"), pk=()),
        table("public.Legado", col("Codigo"), pk=()),
    )
    return with_etl(s, etl_unit())


def find(cat: Catalog, aspect: str, layer: str, source: str = "") -> AspectResult:
    return next(r for r in cat.results if (r.aspect, r.layer, r.source) == (aspect, layer, source))


def variants(result: AspectResult) -> dict[str, int]:
    return {v.label: v.count for v in result.variants}


def test_name_style_labels() -> None:
    assert name_style("cliente_id") == "snake"
    assert name_style("id") == "snake"
    assert name_style("clientenomecompleto") == "concatenated"  # 19 lowercase chars, no separator
    assert name_style("clientenome") == "snake"  # < 13 chars
    assert name_style("CARDCODE") == "upper"
    assert name_style("CardCode") == "camel"
    assert name_style("Name__c") == "crm_suffix"
    assert name_style("u_regiao") == "erp_udf"
    assert name_style("Nome Cliente") == "special"
    assert name_style("a@b") == "special"
    assert name_style("Cod_Cliente") == "other"


def test_layers_and_none_group() -> None:
    cat = build_catalog(full_snapshot(), profile())
    assert {r.layer for r in cat.results} == {"raw", "trusted", "refined", "(none)", "(etl)"}
    assert variants(find(cat, "name_style_tables", "(none)")) == {"camel": 1}


def test_raw_source_via_etl_glob_and_unknown() -> None:
    cat = build_catalog(full_snapshot(), profile())
    assert cat.sources == ("crm", "erp", "unknown")
    assert cat.unknown_source_tables == 1
    assert variants(find(cat, "name_style_columns", "raw", "erp")) == {"camel": 2, "erp_udf": 1}
    assert variants(find(cat, "name_style_columns", "raw", "crm")) == {"concatenated": 1, "crm_suffix": 1}
    assert variants(find(cat, "name_style_columns", "raw", "unknown")) == {"snake": 1}
    assert all(r.adherence is None for r in cat.results if r.layer == "raw")


def test_etl_wins_over_glob_and_match_is_case_insensitive() -> None:
    # raw.account matches the crm glob, but the unit writes it (RAW.Account) from the erp connection
    cat = build_catalog(with_etl(full_snapshot(), etl_unit("RAW.Account")), profile())
    assert "crm_suffix" in variants(find(cat, "name_style_columns", "raw", "erp"))


def test_unmapped_etl_connection_falls_back_to_glob() -> None:
    prof = make_profile(
        {
            "layers": [{"name": "raw", "schema": "raw"}],
            "sources": [{"name": "crm", "tables": ["raw.account"]}, {"name": "erp", "connections": ["other"]}],
        }
    )
    cat = build_catalog(with_etl(snap(table("raw.account", col("a"), pk=())), etl_unit("raw.account")), prof)
    assert cat.sources == ("crm",)


def test_view_prefix_variants_and_adherence() -> None:
    r = find(build_catalog(full_snapshot(), profile()), "view_prefix", "trusted")
    assert variants(r) == {"vw_": 2, "v_": 1, "estoque_": 1}
    assert r.adherence is not None and (r.adherence.ok, r.adherence.total, r.adherence.pct) == (2, 4, 50.0)
    assert {d.current: d.suggestion for d in r.adherence.deviations} == {
        "v_estoque": "vw_estoque",
        "estoque_atual": "vw_estoque_atual",
    }


def test_concept_prefix_literal_underscore_and_suggestions() -> None:
    r = find(build_catalog(full_snapshot(), profile()), "concept_prefix", "trusted")
    counts = variants(r)
    assert counts["status:st_"] == 1 and counts["status:status_"] == 1
    assert counts["data:data_"] == 1 and counts["valor:valor_"] == 1
    assert r.adherence is not None
    sugg = {d.current: d.suggestion for d in r.adherence.deviations}
    assert sugg["valor_total"] == "vl_total"
    assert sugg["data_pedido"] == "dt_pedido"
    assert sugg["status_x"] == "st_x"
    # the underscore is literal: neither "stXx" nor "stoque" is an st_ column
    s = snap(table("trusted.t", col("status_x"), col("stXx"), col("stoque"), pk=()))
    assert variants(find(build_catalog(s, profile()), "concept_prefix", "trusted")) == {"status:status_": 1}


def test_concept_prefix_dedupes_redundancy_after_swap() -> None:
    s = snap(table("trusted.t", col("vlr_valor_frete", "numeric"), col("data_dt_x", "date"), pk=()))
    r = find(build_catalog(s, profile()), "concept_prefix", "trusted")
    assert r.adherence is not None
    assert {d.current: d.suggestion for d in r.adherence.deviations} == {
        "vlr_valor_frete": "vl_frete",
        "data_dt_x": "dt_x",
    }


def test_redundancy_examples() -> None:
    r = find(build_catalog(full_snapshot(), profile()), "redundancy", "trusted")
    assert r.adherence is not None
    sugg = {d.current: d.suggestion for d in r.adherence.deviations}
    assert sugg["dt_data_entrega"] == "dt_entrega"
    assert sugg["vl_valor_frete"] == "vl_frete"
    assert sugg["cd_codigo_deposito"] == "cd_deposito"
    assert sugg["id_carga_id"] == "id_carga"
    assert sugg["id_id"] is None
    assert sugg["vw_view_vendas"] == "vw_vendas"
    assert sugg["dt_dataentrega"] == "dt_entrega"
    assert sugg["dt_dataentregaprevista"] == "dt_entregaprevista"
    assert "dt_criacao" not in sugg
    assert variants(r)["redundant"] == len(sugg)
    assert r.adherence.ok + len(sugg) == r.adherence.total


def test_prefix_type_mismatch() -> None:
    r = find(build_catalog(full_snapshot(), profile()), "prefix_type", "trusted")
    assert variants(r)["dt_:integer"] == 1 and variants(r)["dt_:date"] >= 1
    assert r.adherence is not None
    devs = {d.current: d for d in r.adherence.deviations}
    assert devs["dt_expedicao (integer)"].reason == "dt_ expects date/timestamp/timestamptz, found integer"
    assert devs["dt_expedicao (integer)"].suggestion is None
    assert devs["qt_item (text)"].object == "trusted.estoque_atual"


def test_word_separation_only_in_conventions_layers() -> None:
    cat = build_catalog(full_snapshot(), profile())
    r = find(cat, "word_separation", "trusted")
    assert r.adherence is not None
    # a segment that splits into known words (vocabulary from the catalog) is concatenated
    assert {d.current: d.suggestion for d in r.adherence.deviations} == {"dt_dataentrega": "dt_entrega"}
    assert variants(r)["concatenated"] == 1
    assert not any(x.aspect == "word_separation" and x.layer in ("raw", "(none)") for x in cat.results)


def test_table_names() -> None:
    s = snap(
        table("raw.clientes", pk=()),
        table("raw.produto", pk=()),
        table("raw.oinv", pk=()),
        table("raw.inv1", pk=()),
        table("raw.lead__c", pk=()),
        table("raw.guia_cargas", pk=()),
        view("raw.vw_x"),
    )
    prof = make_profile({"layers": [{"name": "raw", "schema": "raw"}]})
    got = variants(find(build_catalog(s, prof), "table_names", "raw", "unknown"))
    assert got["plural"] == 2 and got["singular"] == 1 and got["code_style"] == 2 and got["crm_suffix"] == 1
    assert got["prefix:guia_"] == 1 and got["prefix:(none)"] == 4
    assert "prefix:vw_" not in got  # views are not tables


def test_etl_names() -> None:
    got = variants(find(build_catalog(full_snapshot(), profile()), "etl_names", "(etl)"))
    assert got["file_prefix:raw"] == 1
    assert got["step:generic"] == 1 and got["step:descriptive"] == 1  # "Table output" vs "Ler OCRD"
    assert got["connection:ERP_HANA"] == 1


def test_no_etl_no_etl_aspect() -> None:
    cat = build_catalog(snap(table("trusted.t", col("a"), pk=())), profile())
    assert not any(r.aspect == "etl_names" for r in cat.results)


def test_adherence_only_in_configured_layers_and_standards() -> None:
    cat = build_catalog(full_snapshot(), profile())
    assert all(r.adherence is None for r in cat.results if r.layer in ("raw", "(none)", "(etl)"))
    assert find(cat, "name_style_columns", "trusted").adherence is None  # no standard for name style
    plain = build_catalog(full_snapshot(), make_profile({"layers": [{"name": "trusted", "schema": "trusted"}]}))
    assert all(r.adherence is None for r in plain.results)
    assert variants(find(plain, "view_prefix", "trusted"))["vw_"] == 2


def test_ignore_schemas_excluded() -> None:
    prof = make_profile({"ignore_schemas": ["public"], "layers": [{"name": "trusted", "schema": "trusted"}]})
    cat = build_catalog(full_snapshot(), prof)
    assert all("Legado" not in v.examples for r in cat.results for v in r.variants)
    assert any(r.layer == "(none)" for r in cat.results)  # raw has no layer here, and is still catalogued


def test_examples_capped_sorted_and_deterministic() -> None:
    s = snap(table("trusted.t", *[col(f"col_{c}") for c in "edcba"], pk=()))
    r = find(build_catalog(s, profile()), "name_style_columns", "trusted")
    assert r.variants[0].examples == ("col_a", "col_b", "col_c")
    a, b = build_catalog(full_snapshot(), profile()), build_catalog(full_snapshot(), profile())
    assert a == b and a.to_json() == b.to_json()


def test_word_separation_segmentation_vs_single_words() -> None:
    s = snap(
        table(
            "trusted.t",
            col("dt_fabricacao", "date"),
            col("nm_responsavel"),
            col("nm_transportadora"),
            col("dt_desembarque", "date"),
            col("id_ocorrencia", "int8"),
            col("id_fiscalvendedor", "int8"),
            col("id_unidadenegocio", "int8"),
            col("id_idproprietario", "int8"),
            col("id_fiscal", "int8"),
            col("id_vendedor", "int8"),
            col("id_unidade", "int8"),
            col("id_negocio", "int8"),
            col("id_proprietario", "int8"),
            pk=(),
        )
    )
    p = profile(concepts={**CONCEPTS, "nome": {"prefix": "nm_"}})
    r = find(build_catalog(s, p), "word_separation", "trusted")
    assert r.adherence is not None
    assert {d.current: d.suggestion for d in r.adherence.deviations} == {
        "id_fiscalvendedor": "id_fiscal_vendedor",
        "id_unidadenegocio": "id_unidade_negocio",
        "id_idproprietario": None,  # id_proprietario already exists in the same table
    }
    assert variants(r)["separated"] == 10


def test_word_separation_config_vocabulary() -> None:
    s = snap(table("trusted.t", col("id_fretecarga", "int8"), pk=()))
    r0 = find(build_catalog(s, profile()), "word_separation", "trusted")
    assert not r0.adherence or not r0.adherence.deviations
    r1 = find(build_catalog(s, profile(vocabulary=["frete", "carga"])), "word_separation", "trusted")
    assert r1.adherence is not None
    assert [(d.current, d.suggestion) for d in r1.adherence.deviations] == [("id_fretecarga", "id_frete_carga")]


def test_empty_body_suggestions_are_none() -> None:
    s = snap(table("trusted.t", col("status__c"), col("status_"), col("dt_data__c", "date"), pk=()))
    cp = find(build_catalog(s, profile()), "concept_prefix", "trusted")
    assert cp.adherence is not None
    devs = {d.current: d for d in cp.adherence.deviations}
    assert devs["status__c"].suggestion is None and "rename by hand" in devs["status__c"].reason
    assert devs["status_"].suggestion is None
    rd = find(build_catalog(s, profile()), "redundancy", "trusted")
    assert rd.adherence is not None
    d = next(x for x in rd.adherence.deviations if x.current == "dt_data__c")
    assert d.suggestion is None and "rename by hand" in d.reason


def test_detect_by_type() -> None:
    concepts = {**CONCEPTS, "data": {**CONCEPTS["data"], "detect_by_type": True}}
    s = snap(
        table(
            "trusted.t",
            col("data_entrega", "date"),
            col("carga_datacriacao", "date"),
            col("saida_data", "timestamp"),
            col("dt_ok", "date"),
            col("nome", "text"),
            col("id_x", "date"),
            col("datafoo", "date"),
            pk=(),
        ),
        table("trusted.vocab", col("carga_criacao"), pk=()),  # teaches the catalog the word "criacao"
    )
    r = find(build_catalog(s, profile(concepts=concepts)), "concept_prefix", "trusted")
    assert r.adherence is not None
    sugg = {d.current: d.suggestion for d in r.adherence.deviations}
    assert sugg == {
        "data_entrega": "dt_entrega",
        "carga_datacriacao": "dt_carga_criacao",
        "saida_data": "dt_saida",
        "datafoo": "dt_datafoo",
    }
    assert (r.adherence.ok, r.adherence.total) == (2, 6)  # dt_ok and id_x match their own prefixes
    off = find(build_catalog(s, profile()), "concept_prefix", "trusted")
    assert {d.current for d in off.adherence.deviations} == {"data_entrega"}


def test_type_suggestion_drops_suffix_redundant_word() -> None:
    concepts = {**CONCEPTS, "data": {**CONCEPTS["data"], "detect_by_type": True}}
    s = snap(table("trusted.t", col("createddate", "timestamp"), col("created_by"), col("datedate", "date"), pk=()))
    r = find(build_catalog(s, profile(concepts=concepts)), "concept_prefix", "trusted")
    assert r.adherence is not None
    sugg = {d.current: d.suggestion for d in r.adherence.deviations}
    assert sugg["createddate"] == "dt_created"


def test_vocabulary_words_are_never_split_and_parts_need_four_letters() -> None:
    s = snap(
        table(
            "trusted.t",
            col("nr_telefone"),
            col("ds_tele"),
            col("ds_fone"),
            col("nr_identidade"),
            col("id_entidade", "int8"),
            pk=(),
        )
    )
    p = profile(
        concepts={**CONCEPTS, "numero": {"prefix": "nr_"}, "descricao": {"prefix": "ds_"}},
        vocabulary=["telefone", "identidade"],
    )
    r = find(build_catalog(s, p), "word_separation", "trusted")
    assert not (r.adherence and r.adherence.deviations)


def test_short_catalog_words_are_not_split_parts() -> None:
    s = snap(table("trusted.t", col("id_abc"), col("id_def"), col("id_abcdef"), pk=()))
    r = find(build_catalog(s, profile()), "word_separation", "trusted")
    assert not (r.adherence and r.adherence.deviations)


def test_build_catalog_is_fast_on_large_snapshots() -> None:
    import time

    tables = [
        table(f"trusted.t{i}", *(col(f"id_campo{j}x{i % 7}", "int8") for j in range(15)), pk=()) for i in range(2500)
    ]
    start = time.perf_counter()
    build_catalog(snap(*tables), profile())
    assert time.perf_counter() - start < 5


def test_suggestion_colliding_with_existing_column_is_dropped() -> None:
    s = snap(table("trusted.t", col("dt_entrega", "date"), col("data_entrega", "date"), pk=()))
    r = find(build_catalog(s, profile()), "concept_prefix", "trusted")
    assert r.adherence is not None
    d = next(x for x in r.adherence.deviations if x.current == "data_entrega")
    assert d.suggestion is None and "rename by hand: dt_entrega already exists" in d.reason


def test_two_columns_with_the_same_suggestion_are_both_dropped() -> None:
    s = snap(table("trusted.t", col("data_entrega", "date"), col("date_entrega", "date"), pk=()))
    r = find(build_catalog(s, profile()), "concept_prefix", "trusted")
    assert r.adherence is not None
    assert all(d.suggestion is None and "rename by hand" in d.reason for d in r.adherence.deviations)
    assert len(r.adherence.deviations) == 2


def test_suggestions_over_63_chars_are_dropped() -> None:
    s = snap(table("trusted.t", col("data_" + "a" * 70, "date"), pk=()))
    r = find(build_catalog(s, profile()), "concept_prefix", "trusted")
    assert r.adherence is not None
    assert r.adherence.deviations[0].suggestion is None and "63" in r.adherence.deviations[0].reason


def test_detect_by_type_skips_columns_with_other_concepts_alternatives() -> None:
    concepts = {**CONCEPTS, "data": {**CONCEPTS["data"], "detect_by_type": True}}
    s = snap(table("trusted.t", col("valor_data", "date"), col("cod_entrega", "date"), col("livre", "date"), pk=()))
    r = find(build_catalog(s, profile(concepts=concepts)), "concept_prefix", "trusted")
    assert r.adherence is not None
    current = {d.current for d in r.adherence.deviations}
    assert "livre" in current
    cod = next(d for d in r.adherence.deviations if d.current == "cod_entrega")
    assert "concept 'codigo'" in cod.reason  # not reported as a missing dt_ column
    dev = next(d for d in r.adherence.deviations if d.current == "valor_data")
    assert "concept 'valor'" in dev.reason


def test_real_words_seen_standalone_are_not_split() -> None:
    s = snap(
        table(
            "trusted.t",
            col("cd_exportacao"),
            col("dt_exportacao", "date"),
            col("cd_importacao"),
            col("dt_importacao", "date"),
            col("nm_sobrenome"),
            col("ds_sobrenome"),
            col("vl_sobretaxa"),
            col("cd_sobretaxa"),
            col("fl_autolancado"),
            col("cd_autolancado"),
            col("cd_orderitem"),
            col("dt_orderitem", "date"),
            col("cd_export"),
            col("cd_acao"),
            col("cd_import"),
            col("cd_sobre"),
            col("cd_nome"),
            col("cd_order"),
            col("cd_item"),
            col("id_fiscalvendedor", "int8"),
            col("id_fiscal", "int8"),
            col("id_vendedor", "int8"),
            pk=(),
        ),
        table("trusted.vw", col("vw_notafiscal"), col("vw_nota"), col("vw_fiscal"), pk=()),
    )
    r = find(build_catalog(s, profile()), "word_separation", "trusted")
    devs = {d.current for d in (r.adherence.deviations if r.adherence else ())}
    assert not devs & {"cd_exportacao", "dt_exportacao", "cd_importacao", "cd_orderitem", "cd_sobretaxa", "fl_autolancado"}
    assert not devs & {"nm_sobrenome", "ds_sobrenome"}
    assert "id_fiscalvendedor" in devs
