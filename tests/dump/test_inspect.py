from __future__ import annotations

from pathlib import Path

import pytest

from sentinel.dump.inspect import DumpInfo, inspect_dump, roles_from_sql
from dump_helpers import custom_header
from sentinel.errors import SentinelError

FIXTURE = Path(__file__).parent.parent / "fixtures" / "dump" / "small.sql"


@pytest.mark.parametrize("vmin", [14, 15])
def test_custom_header(tmp_path, vmin):
    p = tmp_path / "a.dump"
    p.write_bytes(custom_header(vmin))
    assert inspect_dump(p) == DumpInfo("custom", 17, "appdb", frozenset())


def test_custom_old_server_version(tmp_path):
    p = tmp_path / "a.dump"
    p.write_bytes(custom_header(14, server="9.6.2"))
    assert inspect_dump(p).server_major == 9


def test_custom_truncated(tmp_path):
    p = tmp_path / "a.dump"
    p.write_bytes(custom_header(15)[:20])
    info = inspect_dump(p)
    assert info.format == "custom" and info.server_major is None


def test_not_a_dump(tmp_path):
    p = tmp_path / "x.bin"
    p.write_bytes(b"hello world\n" * 10)
    with pytest.raises(SentinelError, match="not a pg_dump file"):
        inspect_dump(p)


def test_plain_fixture():
    info = inspect_dump(FIXTURE)
    assert info.format == "plain"
    assert info.server_major == 16
    assert info.roles == frozenset({"app_owner", "app_reader", "Report User"})


def test_plain_connect_and_default_privs(tmp_path):
    p = tmp_path / "b.sql"
    p.write_text(
        "-- PostgreSQL database dump\n-- Dumped from database version 15.2\n"
        "\\connect shop\nALTER DEFAULT PRIVILEGES FOR ROLE \"Ow\" IN SCHEMA s GRANT SELECT ON TABLES TO PUBLIC;\n"
    )
    info = inspect_dump(p)
    assert info.dbname == "shop"
    assert info.roles == frozenset({"Ow"})


def test_roles_from_sql():
    assert roles_from_sql("ALTER TABLE t OWNER TO bob;\nGRANT ALL ON t TO PUBLIC;") == {"bob"}


@pytest.mark.parametrize(
    ("vmin", "server", "expected"),
    [(15, "15.2", 16), (16, "15.2", 17), (17, "15.2", 17), (16, "18.0", 18), (14, "9.6.2", 9)],
)
def test_custom_archive_version_implies_server_major(tmp_path, vmin, server, expected):
    p = tmp_path / "a.dump"
    p.write_bytes(custom_header(vmin, server=server))
    assert inspect_dump(p).server_major == expected


@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        ('ALTER DEFAULT PRIVILEGES FOR ROLE a IN SCHEMA s GRANT SELECT ON TABLES TO b, "C d";', {"a", "b", "C d"}),
        ("CREATE POLICY p ON t FOR SELECT TO r1, r2 USING (true);", {"r1", "r2"}),
        ("CREATE POLICY p ON t TO PUBLIC, CURRENT_USER WITH CHECK (x > 1);", set()),
        ("CREATE POLICY p ON t TO r3;", {"r3"}),
        ("REVOKE ALL ON TABLE t FROM r4, PUBLIC, SESSION_USER;", {"r4"}),
        ("REVOKE ALL ON TABLE t FROM r5 CASCADE;", {"r5"}),
        ("ALTER DEFAULT PRIVILEGES FOR ROLE a REVOKE ALL ON TABLES FROM r6;", {"a", "r6"}),
        ("GRANT SELECT ON t TO CURRENT_ROLE, r7;", {"r7"}),
    ],
)
def test_role_extraction_extra_statements(sql, expected):
    assert roles_from_sql(sql) == frozenset(expected)
