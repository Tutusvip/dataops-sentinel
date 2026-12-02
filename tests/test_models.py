from sentinel.models import (
    Category,
    Column,
    Dependency,
    Finding,
    ForeignKey,
    Index,
    Severity,
    Snapshot,
    Table,
)


def _sample() -> Snapshot:
    orders = Table(
        schema="app",
        name="orders",
        columns=(Column("id", "bigint", "int8", nullable=False, is_identity=True),),
        primary_key=("id",),
        comment="Orders",
    )
    return Snapshot(
        database="shop",
        tables=(orders,),
        indexes=(
            Index(
                schema="app",
                table="orders",
                name="orders_pkey",
                columns=("id",),
                is_unique=True,
                is_primary=True,
                scans=3,
                definition="CREATE UNIQUE INDEX orders_pkey ON app.orders USING btree (id)",
            ),
        ),
        foreign_keys=(
            ForeignKey("app", "orders", "orders_customer_id_fkey", ("customer_id",), "app", "customers", ("id",)),
        ),
        dependencies=(Dependency("staging.stg_orders", "app.orders"),),
    )


def test_severity_rank_orders_most_severe_first() -> None:
    assert [s.rank for s in Severity] == [0, 1, 2, 3, 4]
    assert Severity.CRITICAL.rank < Severity.INFO.rank


def test_snapshot_json_roundtrip_is_lossless() -> None:
    snap = _sample()
    assert Snapshot.from_json(snap.to_json()) == snap


def test_snapshot_table_lookup_by_fqn() -> None:
    snap = _sample()
    assert snap.table("app.orders").name == "orders"
    assert snap.table("app.nope") is None
    assert snap.indexes[0].table_fqn == "app.orders"
    assert snap.foreign_keys[0].ref_fqn == "app.customers"


def test_finding_fingerprint_is_stable_and_ignores_message_and_severity() -> None:
    a = Finding("STR_NO_PK", Category.STR, Severity.HIGH, "table", "app.orders", "msg one")
    b = Finding("STR_NO_PK", Category.STR, Severity.LOW, "table", "app.orders", "other msg")
    assert a.fingerprint == b.fingerprint
    assert len(a.fingerprint) == 16


def test_partitioned_flag_roundtrips_and_old_snapshots_default_to_false() -> None:
    import json
    from dataclasses import replace

    snap = _sample()
    part = replace(snap, tables=(replace(snap.tables[0], is_partitioned=True),))
    assert Snapshot.from_json(part.to_json()).tables[0].is_partitioned is True
    old = json.loads(snap.to_json())
    del old["tables"][0]["is_partitioned"]
    assert Snapshot.from_json(json.dumps(old)).tables[0].is_partitioned is False


from sentinel.models import DataCheck, Grant, QuerySource, RoleInfo, TableStats


def test_snapshot_roundtrip_with_phase2_fields() -> None:
    snap = Snapshot(
        "shop",
        tables=(Table("app", "orders", columns=(Column("id", "bigint", "int8"),), primary_key=("id",)),),
        queries=(QuerySource("workload", "workload:42", "SELECT 1", calls=3, total_ms=1.5, mean_ms=0.5),),
        grants=(Grant("app.orders", "table", "PUBLIC", "SELECT"),),
        roles=(RoleInfo("admin", True, True),),
        table_stats=(TableStats("app.orders", 10, 2, 1, None),),
        data_checks=(DataCheck("pii:email", "app.orders.note", "app.orders", "note", 100, 3),),
        notes=("pg_stat_statements not installed; workload rules skipped",),
    )
    assert Snapshot.from_json(snap.to_json()) == snap


def test_snapshot_from_old_json_defaults_new_fields() -> None:
    import json

    raw = json.loads(_sample().to_json())
    for key in ("queries", "grants", "roles", "table_stats", "data_checks", "notes"):
        raw.pop(key, None)
    loaded = Snapshot.from_json(json.dumps(raw))
    assert loaded.queries == () and loaded.notes == () and loaded.data_checks == ()


def test_indexed_leading_columns_skips_partial_and_expression_indexes() -> None:
    snap = Snapshot(
        "shop",
        indexes=(
            Index("app", "orders", "a_idx", ("status", "created_at")),
            Index("app", "orders", "b_idx", ("customer_id",), is_partial=True),
            Index("app", "orders", "c_idx", ()),
        ),
    )
    assert snap.indexed_leading_columns == {"app.orders": frozenset({"status"})}
