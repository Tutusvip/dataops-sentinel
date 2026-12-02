from dataclasses import replace

from factories import hits, idx, make_profile, objects, snap, table

from sentinel.models import QuerySource


def with_queries(s, *queries):
    return replace(s, queries=tuple(queries))


def test_qry_rules_report_per_source_with_kind() -> None:
    s = with_queries(
        snap(table("app.orders")),
        QuerySource("view", "app.v_all", "SELECT * FROM app.orders"),
        QuerySource("function", "app.purge", "DELETE FROM app.orders"),
    )
    [star] = hits("QRY_SELECT_STAR", s)
    assert star.object_name == "app.v_all"
    assert star.message.endswith("[view]")
    assert objects("QRY_UPDATE_DELETE_NO_WHERE", s) == {"app.purge"}


def test_workload_messages_carry_an_ascii_snippet_and_skip_system_queries() -> None:
    s = with_queries(
        snap(table("app.orders")),
        QuerySource(
            "workload", "workload:1", "SELECT *\n FROM app.orders WHERE note = 'ação'", calls=5, total_ms=900.0, mean_ms=180.0
        ),
        QuerySource("workload", "workload:2", "SELECT * FROM pg_catalog.pg_class", calls=99, total_ms=5000.0, mean_ms=50.0),
    )
    [star] = hits("QRY_SELECT_STAR", s)
    assert star.object_name == "workload:1"
    assert star.message.isascii()
    assert "SELECT * FROM app.orders" in star.message
    assert objects("QRY_TOP_COST", s) == {"workload:1"}


def test_top_cost_respects_profile_limit() -> None:
    queries = [
        QuerySource("workload", f"workload:{i}", f"SELECT id FROM app.orders WHERE id = {i}", calls=1, total_ms=float(i), mean_ms=float(i))
        for i in range(5)
    ]
    s = with_queries(snap(table("app.orders")), *queries)
    p = make_profile({"queries": {"top_cost_report": 2}})
    assert objects("QRY_TOP_COST", s, p) == {"workload:4", "workload:3"}


def test_function_on_indexed_column_uses_snapshot_indexes() -> None:
    s = with_queries(
        snap(table("app.users"), indexes=[idx("app.users", "users_email_idx", "email")]),
        QuerySource("view", "app.v_lookup", "SELECT id FROM app.users WHERE lower(email) = 'x'"),
    )
    assert objects("QRY_FUNCTION_ON_INDEXED_COLUMN", s) == {"app.v_lookup"}


def test_unparseable_source_is_info_not_crash() -> None:
    s = with_queries(snap(), QuerySource("function", "app.weird", "BEGIN RETURN 1; END"))
    [hit] = hits("QRY_UNPARSEABLE", s)
    assert hit.object_name == "app.weird"


def test_workload_etl_statements_are_not_destructive_findings_but_functions_are() -> None:
    s = with_queries(
        snap(table("app.orders")),
        QuerySource("workload", "workload:1", "TRUNCATE TABLE app.orders", calls=1, total_ms=1.0, mean_ms=1.0),
        QuerySource("workload", "workload:2", "DELETE FROM app.orders", calls=1, total_ms=1.0, mean_ms=1.0),
        QuerySource("function", "app.reload", "DELETE FROM app.orders; TRUNCATE app.stage"),
    )
    assert objects("QRY_DESTRUCTIVE_DDL", s) == {"app.reload"}
    assert objects("QRY_UPDATE_DELETE_NO_WHERE", s) == {"app.reload"}


def test_etl_sources_skip_destructive_rules_and_system_only_sql() -> None:
    s = with_queries(
        snap(),
        QuerySource("etl", "etl:a.ktr#s1", "TRUNCATE TABLE app.orders"),
        QuerySource("etl", "etl:a.ktr#s2", "DELETE FROM app.orders"),
        QuerySource("etl", "etl:a.ktr#s3", "SELECT * FROM pg_catalog.pg_class"),
        QuerySource("etl", "etl:a.ktr#s4", "SELECT * FROM app.orders"),
    )
    assert objects("QRY_DESTRUCTIVE_DDL", s) == set()
    assert objects("QRY_UPDATE_DELETE_NO_WHERE", s) == set()
    assert objects("QRY_SELECT_STAR", s) == {"etl:a.ktr#s4"}


RELOAD = "TRUNCATE trusted.x; INSERT INTO trusted.x SELECT a FROM raw.y;"


def _reload(*bodies: str, kind: str = "function") -> tuple:
    return with_queries(snap(), *(QuerySource(kind, f"app.f{i}", b) for i, b in enumerate(bodies)))


def test_truncate_reload_fires_by_default() -> None:
    assert objects("QRY_DESTRUCTIVE_DDL", _reload(RELOAD)) == {"app.f0"}


def test_allow_truncate_reload_skips_only_the_reload_pattern() -> None:
    p = make_profile({"queries": {"allow_truncate_reload": True}})
    s = _reload(
        RELOAD,  # f0 ok
        "TRUNCATE trusted.x;",  # f1 no INSERT
        "TRUNCATE trusted.x; INSERT INTO trusted.z SELECT 1;",  # f2 other table
        RELOAD + " DROP TABLE trusted.old;",  # f3 DROP still fires
        "INSERT INTO trusted.x SELECT 1; TRUNCATE trusted.x, trusted.y; INSERT INTO trusted.y SELECT 1;",  # f4 ok, order-insensitive
        "TRUNCATE trusted.x; INSERT INTO trusted.x SELECT 1; ALTER TABLE trusted.x ADD c int;",  # f5 ALTER fires
    )
    assert objects("QRY_DESTRUCTIVE_DDL", s, p) == {"app.f1", "app.f2", "app.f3", "app.f5"}


def test_allow_truncate_reload_does_not_hide_other_rules() -> None:
    p = make_profile({"queries": {"allow_truncate_reload": True}})
    s = _reload(RELOAD + " DELETE FROM trusted.x;")
    assert objects("QRY_UPDATE_DELETE_NO_WHERE", s, p) == {"app.f0"}


def test_top_cost_ignores_sentinels_own_probes() -> None:
    from sentinel.models import SENTINEL_MARKER

    s = with_queries(
        snap(table("app.orders")),
        QuerySource("workload", "workload:own", f"{SENTINEL_MARKER} SELECT count(*) FROM app.orders", calls=9, total_ms=9999.0, mean_ms=1.0),
        QuerySource("workload", "workload:app", "SELECT id FROM app.orders", calls=1, total_ms=1.0, mean_ms=1.0),
    )
    assert objects("QRY_TOP_COST", s) == {"workload:app"}
