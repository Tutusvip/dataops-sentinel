from factories import col, dep, hits, make_profile, objects, snap, table, view

from sentinel.rules.custom import check_custom
from sentinel.rules.layers import layer_of

LAYERED = {
    "layers": [
        {"name": "staging", "schema": "staging", "prefix": "stg_", "reads_from": []},
        {"name": "marts", "schema": "marts", "prefix": ["dim_", "fct_"], "reads_from": ["staging", "marts"]},
    ]
}


def test_layer_of_prefers_prefix_and_respects_schema() -> None:
    p = make_profile(LAYERED)
    assert layer_of("staging", "stg_orders", p.layers).name == "staging"
    assert layer_of("marts", "orders_summary", p.layers) is None
    assert layer_of("app", "stg_x", p.layers) is None
    assert layer_of("anything", "fct_sales", make_profile().layers).name == "marts"


def test_layer_without_prefix_matches_by_schema() -> None:
    p = make_profile({"layers": [{"name": "raw", "schema": "raw"}]})
    assert layer_of("raw", "whatever", p.layers).name == "raw"


def test_prefix_match_flags_missing_prefix_and_wrong_schema() -> None:
    p = make_profile(LAYERED)
    s = snap(view("marts.orders_summary"), view("marts.fct_orders"), view("marts.stg_leak"), view("staging.stg_orders"))
    by_object = {h.object_name: h for h in hits("LAY_PREFIX_MATCH", s, p)}
    assert set(by_object) == {"marts.orders_summary", "marts.stg_leak"}
    assert by_object["marts.stg_leak"].fix_sql == "ALTER VIEW marts.stg_leak SET SCHEMA staging;"
    assert "dim_/fct_" in by_object["marts.orders_summary"].message


def test_dependency_direction_flags_edges_not_in_reads_from() -> None:
    p = make_profile(LAYERED)
    s = snap(
        table("app.orders"),
        view("staging.stg_orders"),
        view("staging.stg_orders_enriched"),
        view("marts.fct_orders"),
        deps=[
            dep("staging.stg_orders", "app.orders"),
            dep("staging.stg_orders_enriched", "staging.stg_orders"),
            dep("marts.fct_orders", "staging.stg_orders"),
        ],
    )
    [hit] = hits("LAY_DEPENDENCY_DIRECTION", s, p)
    assert hit.object_name == "staging.stg_orders_enriched->staging.stg_orders"
    assert "allowed: sources only" in hit.message


def test_orphan_only_for_layers_that_other_layers_read() -> None:
    p = make_profile({**LAYERED, "rules": {"LAY_ORPHAN": {"enabled": True}}})
    s = snap(
        view("staging.stg_orders"),
        view("staging.stg_unused"),
        view("marts.fct_orders"),
        deps=[dep("marts.fct_orders", "staging.stg_orders")],
    )
    assert objects("LAY_ORPHAN", s, p) == {"staging.stg_unused"}


def test_custom_rules() -> None:
    p = make_profile(
        {
            **LAYERED,
            "custom_rules": [
                {
                    "id": "ACME_AUDIT_COLS",
                    "description": "marts need audit columns",
                    "applies_to": {"layer": "marts", "object_type": "any"},
                    "require_columns": ["created_at"],
                },
                {"id": "ACME_NO_PASSWORD", "description": "no plain passwords", "forbid_columns": ["password"]},
                {
                    "id": "ACME_NAMES",
                    "description": "app tables use only letters",
                    "applies_to": {"schema": "app"},
                    "name_pattern": "[a-z]+(_[a-z]+)*",
                },
                {"id": "ACME_DOCS", "description": "views need comments", "applies_to": {"object_type": "view"}, "require_comment": True},
            ],
        }
    )
    s = snap(
        view("marts.fct_orders", col("id", "int8")),
        view("marts.fct_ok", col("created_at", "timestamptz"), comment=None),
        table("app.users", col("id", "int8"), col("password")),
        table("app.orders2"),
    )

    def found(rule_id: str) -> set[str]:
        custom = next(r for r in p.custom_rules if r.id == rule_id)
        return {h.object_name for h in check_custom(custom, s, p)}

    assert found("ACME_AUDIT_COLS") == {"marts.fct_orders.created_at"}
    assert found("ACME_NO_PASSWORD") == {"app.users.password"}
    assert found("ACME_NAMES") == {"app.orders2"}
    assert found("ACME_DOCS") == {"marts.fct_ok"}


def test_cycle_detection_reports_each_strongly_connected_component_once() -> None:
    s = snap(
        view("app.v1"),
        view("app.v2"),
        view("app.v3"),
        table("app.t"),
        deps=[
            dep("app.v1", "app.f"),
            dep("app.f", "app.v2"),
            dep("app.v2", "app.v1"),
            dep("app.v3", "app.t"),
            dep("app.self", "app.self"),
        ],
    )
    assert objects("LAY_CYCLE", s) == {"cycle:app.f,app.v1,app.v2", "cycle:app.self"}
