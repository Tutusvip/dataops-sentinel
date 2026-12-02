from dataclasses import replace

from factories import col, fk, hits, idx, objects, snap, table, view


def test_no_pk_only_for_tables() -> None:
    s = snap(table("app.logs", col("msg"), pk=()), view("app.v_logs"))
    [hit] = hits("STR_NO_PK", s)
    assert hit.object_name == "app.logs"
    assert "GENERATED ALWAYS AS IDENTITY PRIMARY KEY" in hit.fix_sql


def test_fk_not_indexed_uses_leading_columns_and_ignores_partial_indexes() -> None:
    orders = table(
        "app.orders",
        col("id", "int8"),
        col("customer_id", "int8"),
        col("store_id", "int8"),
        col("seller_id", "int8"),
        col("created_at", "timestamptz"),
    )
    s = snap(
        orders,
        table("app.customers"),
        table("app.stores"),
        table("app.sellers"),
        indexes=[
            idx("app.orders", "orders_customer_id_idx", "customer_id"),
            idx("app.orders", "orders_created_store_idx", "created_at", "store_id"),
            idx("app.orders", "orders_seller_partial_idx", "seller_id", partial=True),
        ],
        fks=[
            fk("app.orders", ("customer_id",), "app.customers"),
            fk("app.orders", ("store_id",), "app.stores"),
            fk("app.orders", ("seller_id",), "app.sellers"),
        ],
    )
    found = hits("STR_FK_NOT_INDEXED", s)
    assert {h.object_name for h in found} == {"app.orders.store_id", "app.orders.seller_id"}
    assert "CREATE INDEX CONCURRENTLY IF NOT EXISTS orders_store_id_idx ON app.orders (store_id);" in {
        h.fix_sql for h in found
    }


def test_duplicate_index_keeps_unique_and_skips_expression_partial_and_other_methods() -> None:
    s = snap(
        table("app.orders"),
        indexes=[
            idx("app.orders", "orders_code_key", "code", unique=True),
            idx("app.orders", "orders_code_idx", "code"),
            idx("app.orders", "orders_lower_a_idx"),  # expression index (no columns)
            idx("app.orders", "orders_lower_b_idx"),  # expression index (no columns)
            idx("app.orders", "orders_code_p_idx", "code", partial=True),
            idx("app.orders", "orders_code_gin_idx", "code", method="gin"),
        ],
    )
    [hit] = hits("STR_DUPLICATE_INDEX", s)
    assert hit.object_name == "app.orders_code_idx"
    assert "orders_code_key" in hit.message
    assert hit.fix_sql == "DROP INDEX CONCURRENTLY app.orders_code_idx;"


def test_unused_index_ignores_pk_unique_and_unknown_stats() -> None:
    s = snap(
        table("app.orders"),
        indexes=[
            idx("app.orders", "orders_pkey", "id", primary=True, scans=0),
            idx("app.orders", "orders_code_key", "code", unique=True, scans=0),
            idx("app.orders", "orders_a_idx", "a", scans=0),
            idx("app.orders", "orders_b_idx", "b", scans=None),
            idx("app.orders", "orders_c_idx", "c", scans=5),
        ],
    )
    assert objects("STR_UNUSED_INDEX", s) == {"app.orders_a_idx"}


def test_fk_fix_on_partitioned_table_is_not_concurrent() -> None:
    s = snap(
        table("app.events", col("id", "int8"), col("customer_id", "int8"), partitioned=True),
        table("app.customers"),
        fks=[fk("app.events", ("customer_id",), "app.customers")],
    )
    [hit] = hits("STR_FK_NOT_INDEXED", s)
    assert "CONCURRENTLY IF" not in hit.fix_sql
    assert hit.fix_sql.startswith(
        "-- partitioned table: CONCURRENTLY is not supported; this locks writes while building\n"
    )
    assert hit.fix_sql.endswith("CREATE INDEX IF NOT EXISTS events_customer_id_idx ON app.events (customer_id);")


def test_duplicate_index_drop_on_partitioned_table_is_not_concurrent() -> None:
    s = snap(
        table("app.events", partitioned=True),
        indexes=[idx("app.events", "events_a_key", "a", unique=True), idx("app.events", "events_a_idx", "a")],
    )
    [hit] = hits("STR_DUPLICATE_INDEX", s)
    assert hit.fix_sql == "DROP INDEX app.events_a_idx;"


def test_unused_index_skips_partitioned_parents() -> None:
    s = snap(
        table("app.events", partitioned=True),
        table("app.orders"),
        indexes=[idx("app.events", "events_a_idx", "a", scans=0), idx("app.orders", "orders_a_idx", "a", scans=0)],
    )
    assert objects("STR_UNUSED_INDEX", s) == {"app.orders_a_idx"}


def test_type_rules() -> None:
    s = snap(
        table(
            "app.orders",
            col("id", "int8"),
            col("placed_at", "timestamp"),
            col("payload", "json"),
            col("total_price", "float8"),
            col("weight", "float8"),
            col("fee", "money"),
            col("status", "bpchar"),
            col("legacy_id", "int4", default="nextval('app.orders_legacy_id_seq'::regclass)"),
        )
    )
    assert objects("STR_TIMESTAMPTZ", s) == {"app.orders.placed_at"}
    assert objects("STR_JSONB", s) == {"app.orders.payload"}
    assert objects("STR_MONEY_TYPE", s) == {"app.orders.total_price", "app.orders.fee"}
    assert objects("STR_NO_CHAR_N", s) == {"app.orders.status"}
    [identity] = hits("STR_IDENTITY", s)
    assert identity.object_name == "app.orders.legacy_id"
    assert "DROP SEQUENCE app.orders_legacy_id_seq;" in identity.fix_sql


def test_type_rules_skip_views() -> None:
    s = snap(view("app.v_orders", col("placed_at", "timestamp"), col("payload", "json")))
    assert not hits("STR_TIMESTAMPTZ", s)
    assert not hits("STR_JSONB", s)


def test_public_schema_and_missing_comment() -> None:
    s = snap(
        table("public.things"),
        table("app.docs"),
        table("app.undocumented", comment=None),
        view("app.v_x", comment="  "),
    )
    assert objects("STR_PUBLIC_SCHEMA", s) == {"public.things"}
    assert objects("STR_MISSING_COMMENT", s) == {"app.undocumented", "app.v_x"}


def test_implicit_fk_only_for_key_typed_columns_and_guesses_the_reference() -> None:
    s = snap(
        table(
            "app.orders",
            col("id", "int8"),
            col("customer_id", "int8"),
            col("seller_id", "int8"),
            col("external_id", "text"),
        ),
        table("app.customers"),
    )
    by_object = {h.object_name: h for h in hits("STR_IMPLICIT_FK", s)}
    assert set(by_object) == {"app.orders.customer_id", "app.orders.seller_id"}
    assert "REFERENCES app.customers (id) NOT VALID" in by_object["app.orders.customer_id"].fix_sql
    assert by_object["app.orders.seller_id"].fix_sql is None


def test_implicit_fk_ignores_declared_fks() -> None:
    s = snap(
        table("app.orders", col("id", "int8"), col("customer_id", "int8")),
        table("app.customers"),
        indexes=[idx("app.orders", "orders_customer_id_idx", "customer_id")],
        fks=[fk("app.orders", ("customer_id",), "app.customers")],
    )
    assert not hits("STR_IMPLICIT_FK", s)


def test_duplicate_index_opclass_and_desc_are_not_duplicates() -> None:
    """Indexes with different opclass or DESC/NULLS ordering are not duplicates."""
    i1 = idx("app.orders", "orders_code_idx", "code")
    i2 = idx("app.orders", "orders_code_ops_idx", "code")
    i3 = idx("app.orders", "orders_code_desc_idx", "code")

    # Override definitions to have different specs
    i1_def = replace(i1, definition="CREATE INDEX orders_code_idx ON app.orders USING btree (code)")
    i2_def = replace(i2, definition="CREATE INDEX orders_code_ops_idx ON app.orders USING btree (code text_pattern_ops)")
    i3_def = replace(i3, definition="CREATE INDEX orders_code_desc_idx ON app.orders USING btree (code DESC)")

    s = snap(table("app.orders"), indexes=[i1_def, i2_def, i3_def])
    assert not hits("STR_DUPLICATE_INDEX", s)


def test_duplicate_regular_index_no_constraint_warning() -> None:
    """When a regular (non-unique) duplicate is dropped, no constraint warning."""
    s = snap(
        table("app.orders"),
        indexes=[
            idx("app.orders", "orders_code_key", "code", unique=True),
            idx("app.orders", "orders_code_idx", "code"),
        ],
    )
    # The unique one is kept, the regular one is dropped
    [hit] = hits("STR_DUPLICATE_INDEX", s)
    assert hit.object_name == "app.orders_code_idx"
    assert hit.fix_sql == "DROP INDEX CONCURRENTLY app.orders_code_idx;"


def test_duplicate_with_unique_being_dropped_shows_constraint_warning() -> None:
    """When a unique index is the duplicate being dropped, show constraint warning."""
    s = snap(
        table("app.orders"),
        indexes=[
            idx("app.orders", "orders_code_pkey", "code", primary=True),
            idx("app.orders", "orders_code_key", "code", unique=True),
        ],
    )
    # The primary index is kept, the unique one is dropped
    [hit] = hits("STR_DUPLICATE_INDEX", s)
    assert hit.object_name == "app.orders_code_key"
    assert "-- if this index backs a constraint, use ALTER TABLE ... DROP CONSTRAINT instead" in hit.fix_sql
    assert "DROP INDEX CONCURRENTLY app.orders_code_key;" in hit.fix_sql


def test_fk_not_indexed_skips_expression_indexes() -> None:
    """Expression indexes (columns=()) do not count as covering FKs."""
    s = snap(
        table("app.orders", col("id", "int8"), col("customer_id", "int8")),
        table("app.customers"),
        indexes=[
            idx("app.orders", "orders_expr_idx"),  # expression index, no columns
        ],
        fks=[
            fk("app.orders", ("customer_id",), "app.customers"),
        ],
    )
    found = hits("STR_FK_NOT_INDEXED", s)
    assert len(found) == 1
    assert found[0].object_name == "app.orders.customer_id"


def test_identity_with_nullable_column() -> None:
    """Identity migration adds SET NOT NULL for nullable columns."""
    s = snap(
        table(
            "app.orders",
            col("id", "int4", nullable=True, default="nextval('app.orders_id_seq'::regclass)"),
        )
    )
    [hit] = hits("STR_IDENTITY", s)
    assert "SET NOT NULL" in hit.fix_sql
    assert "ADD GENERATED BY DEFAULT AS IDENTITY" in hit.fix_sql


def test_identity_with_quoted_column_name() -> None:
    """Identity migration escapes single quotes in column names and table names."""
    # Test with column name containing single quote
    s = snap(
        table(
            "app.orders",
            col("it's_id", "int4", default="nextval('app.orders_it_id_seq'::regclass)"),
        )
    )
    [hit] = hits("STR_IDENTITY", s)
    # The column name should be escaped in the string literal
    assert "pg_get_serial_sequence('app.orders', 'it''s_id')" in hit.fix_sql

    # Test with table name containing single quote
    s2 = snap(
        table(
            "app.o'rders",
            col("legacy_id", "int4", default="nextval('app.orders_legacy_id_seq'::regclass)"),
        )
    )
    [hit2] = hits("STR_IDENTITY", s2)
    # Both table and column names should be properly escaped
    assert "pg_get_serial_sequence('app.\"o''rders\"', 'legacy_id')" in hit2.fix_sql


def _rel_snap(child_type="int8", parent_pk=("id",), unique_idx=False):
    from factories import col, idx, snap, table

    parent = table("dw.dim", col("id", "int8"), col("alt", "int8"), pk=parent_pk)
    child = table("dw.fato", col("id", "int8"), col("id_dim", child_type), pk=("id",))
    return snap(parent, child, indexes=[idx("dw.dim", "dim_alt_key", "alt", unique=True)] if unique_idx else [])


def _rel(**kw):
    from factories import make_profile

    base = {"child": "dw.fato", "columns": ["id_dim"], "parent": "dw.dim", "parent_columns": ["id"]}
    return make_profile({"relationships": [{**base, **kw}]})


def test_relationship_valid_and_each_problem_is_a_hit() -> None:
    from factories import hits

    assert hits("STR_RELATIONSHIP_INVALID", _rel_snap(), _rel()) == []
    [h] = hits("STR_RELATIONSHIP_INVALID", _rel_snap(child_type="text"), _rel())
    assert h.object_name == "rel:dw.fato->dw.dim#type:id_dim" and "type mismatch" in h.message
    [h] = hits("STR_RELATIONSHIP_INVALID", _rel_snap(), _rel(parent="dw.nope"))
    assert "does not exist" in h.message
    [h] = hits("STR_RELATIONSHIP_INVALID", _rel_snap(), _rel(columns=["zzz"]))
    assert "dw.fato.zzz" in h.message
    [h] = hits("STR_RELATIONSHIP_INVALID", _rel_snap(), _rel(parent_columns=["alt"]))
    assert "parent key is not unique" in h.message
    assert hits("STR_RELATIONSHIP_INVALID", _rel_snap(unique_idx=True), _rel(parent_columns=["alt"])) == []


def test_two_problems_on_one_relationship_are_two_findings() -> None:
    from factories import col, make_profile, snap, table
    from sentinel.engine import record_audit
    from sentinel.store import Store

    s = snap(
        table("dw.dim", col("id", "int8"), col("alt", "int8")),
        table("dw.fato", col("id", "int8"), col("k", "text")),
    )
    p = make_profile({"relationships": [{"child": "dw.fato", "columns": ["k"], "parent": "dw.dim", "parent_columns": ["alt"]}]})
    store = Store(":memory:")
    run_id = record_audit(store, p, s)
    found = sorted(f.object_name for f in store.all_findings(run_id) if f.rule_id == "STR_RELATIONSHIP_INVALID")
    assert found == ["rel:dw.fato->dw.dim#not_unique", "rel:dw.fato->dw.dim#type:k"]
