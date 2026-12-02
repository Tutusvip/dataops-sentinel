from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import pytest
from factories import make_profile

from sentinel.etl.model import EtlJob, EtlUnit
from sentinel.etl.readers.base import READERS, ScanContext
from sentinel.etl.scan import scan


def _unit(rel: str, name: str, notes: tuple[str, ...] = ()) -> EtlUnit:
    return EtlUnit(path=rel, kind="fake", name=name, description="", folder_layer=None, notes=notes)


@dataclass
class FakeReader:
    name: str = "fake"
    patterns: tuple[str, ...] = ("*.fake",)

    def read(self, path: Path, rel: str, folder_layer: str | None):
        text = path.read_text()
        if text == "none":
            return None
        if text == "many":
            return (_unit(rel, "a", ("note a",)), _unit(rel, "b"), EtlJob(rel, "j", "", None))
        return _unit(rel, "one")


@pytest.fixture
def fake(monkeypatch):
    monkeypatch.setitem(READERS, "fake", FakeReader())


def test_none_result_lists_file_without_unit(tmp_path, fake) -> None:
    (tmp_path / "x.fake").write_text("none")
    p = scan(tmp_path, make_profile({}))
    assert [(f.path, f.reader) for f in p.files] == [("x.fake", "fake")]
    assert p.units == () and p.jobs == ()


def test_tuple_result_yields_units_and_jobs(tmp_path, fake) -> None:
    (tmp_path / "x.fake").write_text("many")
    p = scan(tmp_path, make_profile({}))
    assert [u.name for u in p.units] == ["a", "b"] and [j.name for j in p.jobs] == ["j"]
    assert p.notes == ("x.fake note a",)


def test_single_result_still_works(tmp_path, fake) -> None:
    (tmp_path / "x.fake").write_text("one")
    assert [u.name for u in scan(tmp_path, make_profile({})).units] == ["one"]


class _Claimer:
    name = "claimer"
    patterns: tuple[str, ...] = ()

    def claims(self, rel: str, ctx: ScanContext) -> bool:
        return rel.endswith(".sql") and ctx.in_dbt_models(rel)

    def read(self, path: Path, rel: str, folder_layer: str | None):
        return _unit(rel, "claimed")


def _tree(root: Path, files: dict[str, str]) -> None:
    for rel, text in files.items():
        f = root / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text)


def test_sql_routing_inside_and_outside_dbt_project(tmp_path, monkeypatch) -> None:
    monkeypatch.setitem(READERS, "claimer", _Claimer())
    _tree(
        tmp_path,
        {
            "shop/dbt_project.yml": "name: shop\n",
            "shop/models/a.sql": "select 1",
            "shop/macros/m.sql": "select 2",
            "shop/analyses/q.sql": "select 3",
            "loose/b.sql": "select 4",
            "models/c.sql": "select 5",
        },
    )
    by = {f.path: f.reader for f in scan(tmp_path, make_profile({})).files}
    assert by["shop/models/a.sql"] == "dbt"
    assert by["shop/macros/m.sql"] == "dbt" and by["shop/analyses/q.sql"] == "dbt"  # claimed: no unit, no other reader
    assert by["loose/b.sql"] == "sql" and by["models/c.sql"] == "sql"


def test_custom_model_paths_and_root_project(tmp_path, monkeypatch) -> None:
    monkeypatch.setitem(READERS, "claimer", _Claimer())
    _tree(tmp_path, {"dbt_project.yml": "name: r\nmodel-paths: ['./sql_models/', 'more']\n", "sql_models/a.sql": "select 1", "more/b.sql": "select 1", "models/c.sql": "select 1"})
    by = {f.path: f.reader for f in scan(tmp_path, make_profile({})).files}
    assert by["sql_models/a.sql"] == "dbt" and by["more/b.sql"] == "dbt" and by["models/c.sql"] == "dbt"  # claimed, not a model


def test_obsolete_dbt_project_is_not_a_project(tmp_path, monkeypatch) -> None:
    monkeypatch.setitem(READERS, "claimer", _Claimer())
    _tree(tmp_path, {"backup/dbt_project.yml": "name: old\n", "backup/models/a.sql": "select 1", "ok/dbt_project.yml": "name: ok\n"})
    p = scan(tmp_path, make_profile({}))
    assert p.unit("backup/models/a.sql") is None


def test_builtin_skips(tmp_path) -> None:
    _tree(
        tmp_path,
        {
            "keep.sql": "select 1",
            ".venv/lib/x.sql": "select 1",
            "venv/y.sql": "select 1",
            "lib/site-packages/z.sql": "select 1",
            "pkg/__pycache__/w.sql": "select 1",
            ".git/hooks/h.sql": "select 1",
            "proj/dbt_project.yml": "name: p\n",
            "proj/models/m.sql": "select 1",
            "proj/target/compiled/m.sql": "select 1",
            "proj/dbt_packages/dep/models/d.sql": "select 1",
            "proj/logs/l.sql": "select 1",
            "notdbt/target/t.sql": "select 1",
        },
    )
    paths = {f.path for f in scan(tmp_path, make_profile({})).files}
    assert paths == {"keep.sql", "proj/dbt_project.yml", "proj/models/m.sql", "notdbt/target/t.sql"}


def test_dbt_target_schema_default_is_empty() -> None:
    assert make_profile({}).etl.dbt_target_schema == ""
    assert make_profile({"etl": {"dbt_target_schema": "analytics"}}).etl.dbt_target_schema == "analytics"
