import asyncpg

from sentinel.collectors.catalog import (
    GRANTS_SQL,
    ROLES_SQL,
    TABLE_STATS_SQL,
    _collect_workload,
    collect_snapshot,
)


class FakeConn:
    def __init__(self, has_ext: bool, error: Exception | None = None) -> None:
        self.has_ext, self.error = has_ext, error

    async def fetchval(self, sql: str, *args):
        return 1 if self.has_ext else None

    async def fetch(self, sql: str, *args):
        if self.error:
            raise self.error
        return [
            {"queryid": "1", "query": "SELECT id FROM app.t", "calls": 2, "total_exec_time": 3.0, "mean_exec_time": 1.5},
            {"queryid": "1", "query": "SELECT id FROM app.t /* dup */", "calls": 2, "total_exec_time": 5.0, "mean_exec_time": 2.5},
            {"queryid": "2", "query": "<insufficient privilege>", "calls": 1, "total_exec_time": 1.0, "mean_exec_time": 1.0},
        ]


async def test_workload_notes() -> None:
    sources, notes = await _collect_workload(FakeConn(False), 50)
    assert sources == [] and notes == ["pg_stat_statements not installed; workload rules skipped"]
    sources, notes = await _collect_workload(FakeConn(True), 50)
    assert [s.name for s in sources] == ["workload:1"]
    assert sources[0].sql == "SELECT id FROM app.t"
    assert (sources[0].calls, sources[0].total_ms, sources[0].mean_ms) == (4, 8.0, 2.0)
    assert notes == ["1 workload queries hidden by insufficient privilege"]
    import asyncpg

    sources, notes = await _collect_workload(FakeConn(True, asyncpg.exceptions.InsufficientPrivilegeError("denied")), 50)
    assert sources == [] and notes[0].startswith("pg_stat_statements unavailable (InsufficientPrivilegeError")


class FailingConn:
    def __init__(self, failing: set[str], major: int = 16) -> None:
        self.failing = failing
        self.major = major
        self.sql: list[str] = []

    def get_server_version(self):
        return type("V", (), {"major": self.major})()

    async def fetchval(self, sql: str, *args):
        return "db" if "current_database" in sql else None

    async def fetch(self, sql: str, *args):
        self.sql.append(sql)
        if sql in self.failing:
            raise asyncpg.exceptions.InsufficientPrivilegeError("denied")
        return []


async def test_grants_roles_stats_failures_become_notes() -> None:
    snap = await collect_snapshot(FailingConn({GRANTS_SQL, ROLES_SQL, TABLE_STATS_SQL}), workload_top_n=0)
    assert snap.grants == () and snap.roles == () and snap.table_stats == ()
    assert [n.split(" (")[0] for n in snap.notes] == ["grants unavailable", "roles unavailable", "table stats unavailable"]
    assert all("InsufficientPrivilegeError" in n for n in snap.notes)
    assert (await collect_snapshot(FailingConn(set()), workload_top_n=0)).notes == ()


class RowsConn:
    def __init__(self, queries: list[str]) -> None:
        self.queries = queries

    async def fetchval(self, sql: str, *args):
        return 1

    async def fetch(self, sql: str, *args):
        return [
            {"queryid": str(i), "query": q, "calls": 1, "total_exec_time": 1.0, "mean_exec_time": 1.0}
            for i, q in enumerate(self.queries)
        ]


async def test_workload_keeps_only_dml_and_drops_utility_and_system_statements() -> None:
    queries = [
        "ALTER ROLE app PASSWORD 'hunter2'",
        "VACUUM app.orders",
        "CREATE INDEX i ON app.orders (id)",
        "SELECT id FROM app.orders",
        "  with x as (select 1) select * from app.orders",
        "INSERT INTO app.orders (id) VALUES ($1)",
        "/* trace */ -- note" + chr(10) + " SELECT id FROM app.orders",
        "SELECT * FROM pg_catalog.pg_class",
        "SELECT 1",
    ]
    sources, notes = await _collect_workload(RowsConn(queries), 50)
    assert [s.sql for s in sources] == [queries[3], queries[4], queries[5], queries[6]]
    assert notes == ["3 utility statements ignored in workload"]
    assert "hunter2" not in repr(sources)


async def test_workload_without_utility_adds_no_note_and_truncates_sql() -> None:
    long_sql = "SELECT id FROM app.orders WHERE note = '" + "x" * 5000 + "'"
    sources, notes = await _collect_workload(RowsConn([long_sql]), 50)
    assert notes == [] and len(sources[0].sql) == 2000


def test_atomic_body_wrapper_is_stripped() -> None:
    from sentinel.collectors.catalog import _unwrap_atomic

    assert _unwrap_atomic("BEGIN ATOMIC " + chr(10) + "DELETE FROM app.t;" + chr(10) + "END") == "DELETE FROM app.t;"
    assert _unwrap_atomic("SELECT 1") == "SELECT 1"


async def test_function_query_is_chosen_by_server_version() -> None:
    from sentinel.collectors.catalog import FUNCTIONS_SQL, FUNCTIONS_SQL_LEGACY

    old = FailingConn(set(), major=13)
    await collect_snapshot(old, workload_top_n=0)
    assert FUNCTIONS_SQL_LEGACY in old.sql and FUNCTIONS_SQL not in old.sql
    assert "prosqlbody" not in FUNCTIONS_SQL_LEGACY and "NULL::text AS sqlbody" in FUNCTIONS_SQL_LEGACY
    new = FailingConn(set(), major=14)
    await collect_snapshot(new, workload_top_n=0)
    assert FUNCTIONS_SQL in new.sql and FUNCTIONS_SQL_LEGACY not in new.sql


async def test_workload_drops_sentinels_own_queries() -> None:
    from sentinel.models import SENTINEL_MARKER

    own = f"{SENTINEL_MARKER} SELECT count(*) FROM app.orders"
    sources, _ = await _collect_workload(RowsConn([own, "SELECT id FROM app.orders"]), 50)
    assert [s.sql for s in sources] == ["SELECT id FROM app.orders"]
