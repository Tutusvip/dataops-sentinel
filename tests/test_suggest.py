import yaml
from factories import col, dep, make_profile, snap, table, view

from sentinel.profile.loader import profile_from_dict
from sentinel.suggest import render_yaml, suggest_profile


def test_detects_layers_plurality_and_hungarian_prefix() -> None:
    s = snap(
        *(table(f"app.tb_{n}s") for n in ("order", "customer", "invoice", "item")),
        table("app.tb_audit"),
        view("staging.stg_orders"), view("staging.stg_customers"), view("staging.stg_items"),
        view("marts.fct_sales"), view("marts.dim_customer"), view("marts.fct_returns"),
        deps=[dep("marts.fct_sales", "staging.stg_orders"), dep("staging.stg_orders", "app.tb_orders")],
    )
    data, reasons = suggest_profile(s)
    assert data["naming"]["table_plurality"] == "plural"
    assert data["rules"] == {"NAM_NO_HUNGARIAN": {"enabled": False}}
    layers = {layer["name"]: layer for layer in data["layers"]}
    assert layers["staging"] == {"name": "staging", "schema": "staging", "prefix": ["stg_"], "reads_from": []}
    assert layers["marts"]["prefix"] == ["fct_"]
    assert layers["marts"]["reads_from"] == ["staging"]
    assert "app" not in layers
    assert any("tb_" in r for r in reasons)
    profile_from_dict(data)


def test_no_strong_conventions_gives_minimal_valid_profile() -> None:
    data, reasons = suggest_profile(snap(table("app.orders"), table("app.customer")))
    assert data == {}
    text = render_yaml(data, reasons)
    assert "no strong conventions detected" in text
    assert yaml.safe_load(text) == {"extends": "default"}


def test_boolean_prefix_detection() -> None:
    s = snap(table("app.orders", col("id", "int8"), col("flg_paid", "bool"), col("flg_sent", "bool"), col("flg_void", "bool")))
    data, _ = suggest_profile(s)
    assert data["naming"]["boolean_prefixes"][-1] == "flg_"
    assert set(make_profile().naming.boolean_prefixes) <= set(data["naming"]["boolean_prefixes"])


def test_render_yaml_neutralises_hostile_names() -> None:
    text = render_yaml({}, [], "db\nextends: evil\n# x")
    assert yaml.safe_load(text) == {"extends": "default"}
    assert text.isascii()
    one = render_yaml({}, ["café\r\nfoo: 1"])
    assert yaml.safe_load(one) == {"extends": "default"}
    assert one.isascii() and len(one.splitlines()) == 3


def test_plurality_needs_three_tables() -> None:
    data, _ = suggest_profile(snap(table("app.orders"), table("app.items")))
    assert data == {}


def test_yaml_keyword_schema_round_trips() -> None:
    s = snap(view("yes.x_a"), view("yes.x_b"), view("yes.x_c"))
    data, reasons = suggest_profile(s)
    loaded = yaml.safe_load(render_yaml(data, reasons))
    assert loaded["layers"][0]["name"] == "yes"
    profile_from_dict({k: v for k, v in loaded.items() if k != "extends"})


def test_hungarian_prefix_is_not_a_layer() -> None:
    data, _ = suggest_profile(snap(table("dw.tb_a"), table("dw.tb_b"), table("dw.tb_c")))
    assert "layers" not in data


def _by_name(data):
    return {layer["name"]: layer for layer in data["layers"]}


def test_layers_detected_by_schema_name_without_prefix() -> None:
    s = snap(
        table("raw.invoices"), table("raw.customers"),
        table("trusted.invoices"),
        table("refined.sales"),
        table("app.orders"),
        deps=[dep("refined.sales", "trusted.invoices")],
    )
    data, reasons = suggest_profile(s)
    layers = _by_name(data)
    assert set(layers) == {"raw", "trusted", "refined"}
    assert layers["raw"] == {"name": "raw", "schema": "raw", "prefix": [], "reads_from": []}
    assert layers["trusted"]["reads_from"] == ["raw"]  # conventional order, no dependency evidence
    assert layers["refined"]["reads_from"] == ["trusted"]  # dependency evidence wins
    assert "schema trusted: known layer name -> layer trusted" in reasons


def test_known_layer_name_prefix_variant_and_chain_skips_missing_tier() -> None:
    s = snap(table("bronze_erp.a"), table("gold_fin.b"), table("gold_fin.c"))
    layers = _by_name(suggest_profile(s)[0])
    assert layers["gold_fin"]["reads_from"] == ["bronze_erp"]
    assert layers["bronze_erp"]["reads_from"] == []


def test_schema_name_layers_roundtrip_through_load_profile(tmp_path) -> None:
    from sentinel.profile.loader import load_profile

    s = snap(table("raw.a"), table("trusted.a"), table("refined.a"))
    data, reasons = suggest_profile(s)
    path = tmp_path / "p.yaml"
    path.write_text(render_yaml(data, reasons), encoding="utf-8")
    profile = load_profile(path)
    assert {layer.name for layer in profile.layers} == {"raw", "trusted", "refined"}
    assert {layer.name: layer.reads_from for layer in profile.layers}["refined"] == ["trusted"]
