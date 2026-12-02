import pytest

from sentinel.sql.analysis import analyze, one_line, parse_sql, referenced_tables


def rules(sql: str, **kw) -> list[str]:
    return [i.rule_id for i in analyze(sql, **kw)]


@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        ("SELECT * FROM app.orders", ["QRY_SELECT_STAR"]),
        ("SELECT o.* FROM app.orders o", ["QRY_SELECT_STAR"]),
        ("SELECT count(*) FROM app.orders", []),
        ("SELECT id FROM app.a WHERE EXISTS (SELECT * FROM app.b WHERE b.a_id = a.id)", []),
        ("UPDATE app.orders SET x = 1", ["QRY_UPDATE_DELETE_NO_WHERE"]),
        ("DELETE FROM app.orders", ["QRY_UPDATE_DELETE_NO_WHERE"]),
        ("DELETE FROM app.orders WHERE id = 1", []),
        ("DROP TABLE app.orders", ["QRY_DESTRUCTIVE_DDL"]),
        ("TRUNCATE app.orders", ["QRY_DESTRUCTIVE_DDL"]),
        ("ALTER TABLE app.orders ADD COLUMN x int", ["QRY_DESTRUCTIVE_DDL"]),
        ("SELECT a.id FROM app.a a, app.b b WHERE a.id = b.a_id", ["QRY_IMPLICIT_JOIN"]),
        ("SELECT a.id FROM app.a a JOIN app.b b ON a.id = b.a_id", []),
        ("SELECT a.id FROM app.a a CROSS JOIN app.b b", []),
        ("SELECT id FROM app.a WHERE id NOT IN (SELECT a_id FROM app.b)", ["QRY_NOT_IN_SUBQUERY"]),
        ("SELECT id FROM app.a WHERE id NOT IN (1, 2)", []),
        ("SELECT id FROM app.a WHERE NOT (id IN (SELECT a_id FROM app.b))", ["QRY_NOT_IN_SUBQUERY"]),
        ("SELECT id FROM app.a ORDER BY id LIMIT 10 OFFSET 50000", ["QRY_LARGE_OFFSET"]),
        ("SELECT id FROM app.a ORDER BY id LIMIT 10 OFFSET 10", []),
        ("VACUUM app.orders", []),
        ("garbage sql here ((", ["QRY_UNPARSEABLE"]),
        ("", ["QRY_UNPARSEABLE"]),
        ("SELECT 1; DELETE FROM app.a", ["QRY_UPDATE_DELETE_NO_WHERE"]),
    ],
)
def test_rules_detected(sql: str, expected: list[str]) -> None:
    assert rules(sql) == expected


def test_large_offset_threshold_is_configurable() -> None:
    assert rules("SELECT id FROM app.a OFFSET 500", large_offset=100) == ["QRY_LARGE_OFFSET"]


def test_function_on_indexed_column_resolves_aliases_and_unqualified_tables() -> None:
    indexed = {"app.users": frozenset({"email"})}
    assert rules("SELECT id FROM app.users u WHERE lower(u.email) = 'x'", indexed=indexed) == [
        "QRY_FUNCTION_ON_INDEXED_COLUMN"
    ]
    assert rules("SELECT id FROM users WHERE lower(email) = 'x'", indexed=indexed) == ["QRY_FUNCTION_ON_INDEXED_COLUMN"]
    assert rules("SELECT id FROM app.users WHERE email = lower('X')", indexed=indexed) == []
    assert rules("SELECT id FROM app.users WHERE lower(name) = 'x'", indexed=indexed) == []


def test_parse_is_cached_and_errors_are_ascii() -> None:
    assert parse_sql("SELECT 1") is parse_sql("SELECT 1")
    parsed = parse_sql("SELECT ( FROM")
    assert parsed.error is not None and parsed.error.isascii()


def test_referenced_tables_excludes_ctes_and_normalizes_case() -> None:
    sql = 'WITH x AS (SELECT 1) SELECT * FROM x JOIN App.Orders o ON true JOIN "Sales"."Big" b ON true'
    assert referenced_tables(sql) == {"app.orders", "Sales.Big"}
    assert referenced_tables("not sql ((") == set()


def test_one_line() -> None:
    assert one_line("SELECT *\n   FROM t WHERE a = 'ação'") == "SELECT * FROM t WHERE a = 'a??o'"
    assert one_line("x" * 100, 10) == "xxxxxxx..."


def test_messages_are_ascii_for_quoted_non_ascii_identifiers() -> None:
    indexed = {"app.users": frozenset({"Emáil"})}
    issues = analyze("SELECT id FROM app.users WHERE lower(\"Emáil\") = 'x'", indexed=indexed)
    assert [i.rule_id for i in issues] == ["QRY_FUNCTION_ON_INDEXED_COLUMN"]
    assert all(i.message.isascii() for i in issues)


def test_deeply_nested_sql_is_unparseable_not_a_crash() -> None:
    sql = "SELECT " + "(" * 3000 + "1" + ")" * 3000
    assert rules(sql) == ["QRY_UNPARSEABLE"]
    assert referenced_tables(sql) == set()


def test_unparseable_message_has_no_sqlglot_internals() -> None:
    [issue] = analyze("SELEC * FROM x")
    assert issue.rule_id == "QRY_UNPARSEABLE"
    assert issue.message == "cannot parse SQL (ParseError, line 1, col 12); check syntax"
    assert "Required keyword" not in issue.message


def test_select_star_ignores_cte_star_and_whole_row_function_args() -> None:
    assert rules("WITH x AS (SELECT id FROM app.a) SELECT x.* FROM x") == []
    assert rules("SELECT row_to_json(t.*) FROM app.a t") == []
    assert rules("WITH x AS (SELECT * FROM app.a) SELECT id FROM x") == ["QRY_SELECT_STAR"]
    assert rules("SELECT t.* FROM app.a t") == ["QRY_SELECT_STAR"]


def test_select_star_quoted_cte_is_skipped_but_real_table_flagged() -> None:
    assert rules('WITH "X" AS (SELECT a FROM t) SELECT "X".* FROM "X"') == []
    assert rules('WITH x AS (SELECT a FROM t) SELECT X.* FROM x') == []
    assert rules('SELECT "X".* FROM app.t "X"') == ["QRY_SELECT_STAR"]
    assert rules('WITH "X" AS (SELECT a FROM t) SELECT "x".* FROM "x"') == ["QRY_SELECT_STAR"]


def test_parse_cache_is_bounded() -> None:
    assert parse_sql.cache_info().maxsize == 512


def test_written_tables() -> None:
    from sentinel.sql.analysis import written_tables

    sql = "TRUNCATE TABLE refined.ocorrencias; INSERT INTO refined.ocorrencias (a) SELECT a FROM trusted.ocorrencia"
    assert written_tables(sql) == {"refined.ocorrencias": "truncate_insert"}
    assert written_tables("UPDATE app.t SET a = 1 WHERE id = 2") == {"app.t": "update"}
    assert written_tables("DELETE FROM app.t WHERE id = 1") == {"app.t": "delete"}
    assert written_tables("CREATE TABLE app.c AS SELECT * FROM app.d") == {"app.c": "insert"}
    assert written_tables("SELECT 1") == {}
    assert written_tables("CALL trusted.refresh_x();") == {}
    assert written_tables("not sql ((") == {}


def test_written_tables_multi_truncate_upsert_quotes_and_order() -> None:
    from sentinel.sql.analysis import written_tables

    assert written_tables("TRUNCATE a.x, a.y") == {"a.x": "truncate", "a.y": "truncate"}
    assert written_tables("INSERT INTO a.t (k) VALUES (1) ON CONFLICT (k) DO UPDATE SET k = 2") == {"a.t": "upsert"}
    assert written_tables("INSERT INTO a.t (k) VALUES (1) ON CONFLICT DO NOTHING") == {"a.t": "insert"}
    assert written_tables('INSERT INTO "Raw"."Oinv" (a) VALUES (1)') == {"Raw.Oinv": "insert"}
    assert written_tables("INSERT INTO RAW.Oinv (a) VALUES (1)") == {"raw.oinv": "insert"}
    # merging is order-insensitive for TRUNCATE + INSERT
    assert written_tables("INSERT INTO a.t (k) VALUES (1); TRUNCATE a.t") == {"a.t": "truncate_insert"}
    assert written_tables("TRUNCATE a.t; INSERT INTO a.t (k) VALUES (1)") == {"a.t": "truncate_insert"}


def test_referenced_tables_ignores_created_function_and_procedure_names() -> None:
    fn = "CREATE OR REPLACE FUNCTION trusted.f(a int) RETURNS int AS $$ select 1 $$ LANGUAGE sql"
    proc = "CREATE PROCEDURE p() LANGUAGE sql AS $$ select 1 $$"
    assert referenced_tables(fn) == set()
    assert referenced_tables(proc) == set()
    assert referenced_tables("CREATE TABLE t2 AS SELECT * FROM t1") == {"t1", "t2"}
