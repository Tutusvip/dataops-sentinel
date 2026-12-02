from factories import col, fk, hits, idx, make_profile, objects, snap, table, view


def test_snake_case_flags_tables_and_columns_and_quotes_the_fix() -> None:
    s = snap(table("public.TbCliente", col("id", "int8"), col("NomeCliente")))
    by_object = {h.object_name: h for h in hits("NAM_SNAKE_CASE", s)}
    assert set(by_object) == {"public.TbCliente", "public.TbCliente.NomeCliente"}
    assert by_object["public.TbCliente"].fix_sql == 'ALTER TABLE public."TbCliente" RENAME TO tb_cliente;'
    assert (
        by_object["public.TbCliente.NomeCliente"].fix_sql
        == 'ALTER TABLE public."TbCliente" RENAME COLUMN "NomeCliente" TO nome_cliente;'
    )


def test_snake_case_accepts_good_names() -> None:
    assert not hits("NAM_SNAKE_CASE", snap(table("app.order_items", col("id", "int8"), col("unit_price", "numeric"))))


def test_max_length_flags_names_at_the_63_byte_limit() -> None:
    long_name = "a" * 63
    assert objects("NAM_MAX_LENGTH", snap(table(f"app.{long_name}"), table("app.short"))) == {f"app.{long_name}"}


def test_reserved_word_columns_get_a_suggestion() -> None:
    [hit] = hits("NAM_RESERVED_WORD", snap(table("app.orders", col("id", "int8"), col("user"))))
    assert hit.object_name == "app.orders.user"
    assert hit.fix_sql == 'ALTER TABLE app.orders RENAME COLUMN "user" TO order_user;'


def test_pk_name_flags_single_column_pk_not_named_id() -> None:
    s = snap(
        table("app.orders", col("order_id", "int4"), pk=("order_id",)),
        table("app.order_tags", col("order_id", "int8"), col("tag_id", "int8"), pk=("order_id", "tag_id")),
    )
    assert objects("NAM_PK_NAME", s) == {"app.orders"}


def test_fk_name_requires_id_suffix() -> None:
    s = snap(
        table("app.orders", col("id", "int8"), col("cust", "int8")),
        table("app.customers"),
        fks=[fk("app.orders", ("cust",), "app.customers")],
    )
    [hit] = hits("NAM_FK_NAME", s)
    assert hit.object_name == "app.orders.cust"
    assert "customer_id" in hit.message


def test_boolean_prefix() -> None:
    s = snap(table("app.orders", col("id", "int8"), col("paid", "bool"), col("is_active", "bool")))
    assert objects("NAM_BOOLEAN_PREFIX", s) == {"app.orders.paid"}


def test_temporal_suffix() -> None:
    s = snap(
        table(
            "app.orders",
            col("id", "int8"),
            col("placed", "timestamptz"),
            col("created_at", "timestamptz"),
            col("ship", "date"),
            col("birth_date", "date"),
        )
    )
    assert objects("NAM_TEMPORAL_SUFFIX", s) == {"app.orders.placed", "app.orders.ship"}


def test_no_hungarian_uses_the_snake_form_of_the_name() -> None:
    s = snap(table("public.TbCliente"), table("app.tbl_orders"), table("app.tablets"))
    assert objects("NAM_NO_HUNGARIAN", s) == {"public.TbCliente", "app.tbl_orders"}


def test_plurality_consistent_flags_the_minority() -> None:
    s = snap(table("app.orders"), table("app.customers"), table("app.invoice"))
    assert objects("NAM_PLURALITY_CONSISTENT", s) == {"app.invoice"}


def test_plurality_explicit_singular() -> None:
    p = make_profile({"naming": {"table_plurality": "singular"}})
    assert objects("NAM_PLURALITY_CONSISTENT", snap(table("app.orders"), table("app.invoice")), p) == {"app.orders"}


def test_plurality_tie_is_silent() -> None:
    assert not hits("NAM_PLURALITY_CONSISTENT", snap(table("app.orders"), table("app.invoice")))


def test_index_name_suffixes() -> None:
    s = snap(
        table("app.orders"),
        indexes=[
            idx("app.orders", "orders_pkey", "id", primary=True),
            idx("app.orders", "orders_status", "status"),
            idx("app.orders", "orders_code_key", "code", unique=True),
            idx("app.orders", "orders_ref_idx", "ref"),
        ],
    )
    assert objects("NAM_INDEX_NAME", s) == {"app.orders_status"}


def test_reserved_word_column_tbcliente_user_uses_snake_case() -> None:
    s = snap(table("public.TbCliente", col("id", "int8"), col("user")))
    [hit] = hits("NAM_RESERVED_WORD", s)
    assert hit.object_name == "public.TbCliente.user"
    assert hit.fix_sql == 'ALTER TABLE public."TbCliente" RENAME COLUMN "user" TO tb_cliente_user;'


def test_pk_name_fix_sql() -> None:
    s = snap(table("app.orders", col("order_id", "int4"), pk=("order_id",)))
    [hit] = hits("NAM_PK_NAME", s)
    assert hit.fix_sql == 'ALTER TABLE app.orders RENAME COLUMN order_id TO id;'


def test_pk_name_no_fix_when_id_exists() -> None:
    s = snap(table("app.orders", col("id", "int8"), col("order_id", "int4"), pk=("order_id",)))
    [hit] = hits("NAM_PK_NAME", s)
    assert hit.fix_sql is None
    assert "already exists" in hit.message


def test_fk_name_fix_sql_uses_snake_case_table_name() -> None:
    s = snap(
        table("app.orders", col("id", "int8"), col("cust", "int8")),
        table("app.customers"),
        fks=[fk("app.orders", ("cust",), "app.customers")],
    )
    [hit] = hits("NAM_FK_NAME", s)
    assert hit.fix_sql == "ALTER TABLE app.orders RENAME COLUMN cust TO customer_id;"


def test_boolean_prefix_fix_sql() -> None:
    s = snap(table("app.orders", col("id", "int8"), col("paid", "bool")))
    [hit] = hits("NAM_BOOLEAN_PREFIX", s)
    assert hit.fix_sql == "ALTER TABLE app.orders RENAME COLUMN paid TO is_paid;"


def test_temporal_suffix_fix_sql() -> None:
    s = snap(table("app.orders", col("id", "int8"), col("placed", "timestamptz")))
    [hit] = hits("NAM_TEMPORAL_SUFFIX", s)
    assert hit.fix_sql == "ALTER TABLE app.orders RENAME COLUMN placed TO placed_at;"


def test_no_hungarian_fix_sql() -> None:
    s = snap(table("public.TbCliente", col("tb_name")))
    hits_list = hits("NAM_NO_HUNGARIAN", s)
    by_object = {h.object_name: h for h in hits_list}
    assert by_object["public.TbCliente"].fix_sql == 'ALTER TABLE public."TbCliente" RENAME TO cliente;'
    assert by_object["public.TbCliente.tb_name"].fix_sql == 'ALTER TABLE public."TbCliente" RENAME COLUMN tb_name TO name;'


def test_index_name_fix_sql() -> None:
    s = snap(
        table("app.orders"),
        indexes=[idx("app.orders", "orders_status", "status")],
    )
    [hit] = hits("NAM_INDEX_NAME", s)
    assert hit.fix_sql == 'ALTER INDEX app.orders_status RENAME TO orders_status_idx;'


def test_snake_case_with_quoted_schema_and_embedded_quote() -> None:
    s = snap(table("Sales.TbCliente", col("id", "int8"), col('a"b')))
    by_object = {h.object_name: h for h in hits("NAM_SNAKE_CASE", s)}
    assert set(by_object) == {"Sales.TbCliente", 'Sales.TbCliente.a"b'}
    assert by_object["Sales.TbCliente"].fix_sql == 'ALTER TABLE "Sales"."TbCliente" RENAME TO tb_cliente;'
    assert by_object['Sales.TbCliente.a"b'].fix_sql == 'ALTER TABLE "Sales"."TbCliente" RENAME COLUMN "a""b" TO a_b;'


def test_view_uses_alter_view() -> None:
    s = snap(view("app.OrdersView", col("id", "int8")))
    by_object = {h.object_name: h for h in hits("NAM_SNAKE_CASE", s)}
    assert by_object["app.OrdersView"].fix_sql == 'ALTER VIEW app."OrdersView" RENAME TO orders_view;'


def test_temporal_prefixes_accepted_and_message_mentions_both() -> None:
    p = make_profile({"naming": {"timestamp_prefixes": ["dt_"], "date_prefixes": ["data_"]}})
    s = snap(
        table(
            "app.orders",
            col("id", "int8"),
            col("dt_placed", "timestamptz"),
            col("DT_Other", "timestamp"),
            col("placed", "timestamptz"),
            col("data_ship", "date"),
            col("ship", "date"),
        )
    )
    assert objects("NAM_TEMPORAL_SUFFIX", s, p) == {"app.orders.placed", "app.orders.ship"}
    by = {h.object_name: h for h in hits("NAM_TEMPORAL_SUFFIX", s, p)}
    assert by["app.orders.placed"].message == "timestamp should end with _at or start with dt_"
    assert by["app.orders.ship"].message == "date should end with _date/_on or start with data_"
    assert by["app.orders.placed"].fix_sql == "ALTER TABLE app.orders RENAME COLUMN placed TO placed_at;"


def test_old_snapshot_json_without_is_constraint_loads() -> None:
    import json

    from sentinel.models import Snapshot

    s = snap(table("app.orders"), indexes=[idx("app.orders", "orders_pkey", "id", primary=True)])
    d = json.loads(s.to_json())
    for i in d["indexes"]:
        i.pop("is_constraint", None)
    loaded = Snapshot.from_json(json.dumps(d))
    assert loaded.indexes[0].is_constraint is False


def test_pk_name_default_stays_id() -> None:
    s = snap(table("app.carga", col("id", "int8"), pk=("id",)), table("app.pedido", col("id_pedido", "int8"), pk=("id_pedido",)))
    assert objects("NAM_PK_NAME", s) == {"app.pedido"}


def test_pk_name_template_id_table() -> None:
    p = make_profile({"naming": {"pk_column": "id_{table}"}})
    s = snap(
        table("app.carga", col("id_carga", "int8"), pk=("id_carga",)),
        table("app.pedido", col("id", "int8"), pk=("id",)),
    )
    [hit] = hits("NAM_PK_NAME", s, p)
    assert hit.object_name == "app.pedido"
    assert "expected 'id_pedido'" in hit.message
    assert hit.fix_sql == "ALTER TABLE app.pedido RENAME COLUMN id TO id_pedido;"


def test_pk_name_template_normalizes_special_chars() -> None:
    p = make_profile({"naming": {"pk_column": "id_{table}"}})
    ok = snap(table("dbo.@MINHATABELA", col("id_minhatabela", "int8"), pk=("id_minhatabela",)))
    assert not hits("NAM_PK_NAME", ok, p)
    bad = snap(table("dbo.@LGN-FE  REF", col("id", "int8"), pk=("id",)))
    [hit] = hits("NAM_PK_NAME", bad, p)
    assert "id_lgn_fe_ref" in hit.message


def test_index_name_skips_constraint_backed_indexes() -> None:
    s = snap(
        table("app.orders"),
        indexes=[
            idx("app.orders", "pk_orders", "id", primary=True, constraint=True),
            idx("app.orders", "uq_orders_code", "code", unique=True, constraint=True),
            idx("app.orders", "uq_free", "ref", unique=True),
        ],
    )
    assert objects("NAM_INDEX_NAME", s) == {"app.uq_free"}


def test_no_hungarian_honors_profile_without_vw_prefix() -> None:
    s = snap(table("app.vw_carga", kind="view"), table("app.tb_x"))
    default_like = make_profile({"naming": {"forbidden_prefixes": ["vw_", "tb_"]}})
    assert objects("NAM_NO_HUNGARIAN", s, default_like) == {"app.vw_carga", "app.tb_x"}
    approved = make_profile({"naming": {"forbidden_prefixes": ["tb_"]}})
    assert objects("NAM_NO_HUNGARIAN", s, approved) == {"app.tb_x"}
