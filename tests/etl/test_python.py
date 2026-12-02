from __future__ import annotations

import json
from pathlib import Path

from factories import hits, make_profile, objects, snap

from sentinel.etl import attach_etl
from sentinel.etl.scan import scan
from sentinel.formatting import format_etl_object

ROOT = Path(__file__).parent.parent / "fixtures" / "etl" / "python"
SECRET = "s3cr3t-pw"


def project():
    return scan(ROOT, make_profile())


def test_loader_unit_and_password_flag_only() -> None:
    p = project()
    unit = p.unit("loader.py")
    assert unit.kind == "python" and unit.description == "Carrega vendas do CSV para trusted."
    (conn,) = unit.connections
    assert conn.has_stored_password and conn.host == "db.example.com" and conn.database == "warehouse" and not conn.uses_variables
    assert [(w.table, w.mode) for w in unit.writes] == [("trusted.vendas", "truncate_insert")]
    assert unit.reads == ("raw.clientes", "raw.vendas")
    assert sorted(s.origin for s in unit.statements) == ["read_sql line 13", "text line 11", "text line 12"]
    assert SECRET not in json.dumps(p.to_dict())
    assert SECRET not in format_etl_object(p, "loader.py")


def test_dag_job_tasks_and_hops() -> None:
    job = project().job("dag_orders.py")
    assert job.name == "orders_daily" and job.description == "Carga diaria de pedidos" and job.has_logging
    assert [e.name for e in job.entries] == ["extract", "clean", "left", "right", "publish"]
    assert {(h.source, h.target) for h in job.hops} == {
        ("extract", "clean"), ("clean", "left"), ("clean", "right"), ("left", "publish"), ("right", "publish"),
    }
    assert all(h.condition == "success" and h.enabled for h in job.hops)
    unit = project().unit("dag_orders.py")
    assert [w.table for w in unit.writes] == ["trusted.pedidos"] and unit.reads == ("raw.pedidos",)
    assert "dag_orders.py sql file reference templates/publish.sql at line 9 not analyzed" in project().notes


def test_dynamic_sql_note_and_local_host() -> None:
    p = project()
    assert "dynamic_sql.py dynamic SQL at line 5 not analyzed" in p.notes
    conn = p.unit("dynamic_sql.py").connections[0]
    assert conn.host == "localhost" and not conn.has_stored_password


def test_utility_module_is_none_and_syntax_error_noted() -> None:
    p = project()
    assert p.unit("util.py") is None and p.job("util.py") is None
    assert "broken.py python unparseable" in p.notes


def test_set_downstream_and_decorators(tmp_path) -> None:
    (tmp_path / "d.py").write_text(
        "from airflow.decorators import dag, task\n"
        "@dag(dag_id='dd')\n"
        "def build():\n"
        "    @task\n"
        "    def a(): ...\n"
        "    @task(task_id='bee')\n"
        "    def b(): ...\n"
        "    a() >> b()\n"
        "build()\n",
        encoding="utf-8",
    )
    job = scan(tmp_path, make_profile()).job("d.py")
    assert job.name == "dd" and [(h.source, h.target) for h in job.hops] == [("a", "bee")]
    (tmp_path / "e.py").write_text(
        "from airflow import DAG\nfrom airflow.operators.bash import BashOperator\n"
        "dag = DAG('e')\nx = BashOperator(task_id='x', dag=dag)\ny = BashOperator(task_id='y', dag=dag)\n"
        "x.set_downstream(y)\ny << x\n",
        encoding="utf-8",
    )
    assert [(h.source, h.target) for h in scan(tmp_path, make_profile()).job("e.py").hops] == [("x", "y")]


def test_rules_on_python_connection_and_dag() -> None:
    s = attach_etl(snap(), make_profile(), ROOT)
    assert "etl:loader.py#create_engine line 5" in objects("ETL_STORED_PASSWORD", s)
    assert "etl:loader.py#create_engine line 5" in objects("ETL_HARDCODED_HOST", s)
    assert not any(h.object_name == "etl:dag_orders.py" for h in hits("ETL_NO_LOGGING", s))


def test_multi_dag_file_gives_each_job_a_distinct_object_id(tmp_path) -> None:
    (tmp_path / "two.py").write_text(
        "from airflow import DAG\n"
        "from airflow.operators.bash import BashOperator\n"
        "a = DAG('dag_a')\nb = DAG('dag_b')\n"
        "BashOperator(task_id='t1', dag=a)\nBashOperator(task_id='t2', dag=b)\n",
        encoding="utf-8",
    )
    (tmp_path / "one.py").write_text(
        "from airflow import DAG\nd = DAG('only')\n", encoding="utf-8"
    )
    p = scan(tmp_path, make_profile())
    assert sorted(j.path for j in p.jobs) == ["one.py", "two.py#dag_a", "two.py#dag_b"]
    assert p.job("two.py#dag_b").name == "dag_b"
    assert "dag_b" in format_etl_object(p, "two.py#dag_b") and "airflow_dag" in format_etl_object(p, "two.py#dag_b")
    found = objects("ETL_NO_ERROR_PATH", attach_etl(snap(), make_profile(), tmp_path))
    assert {"etl:two.py#dag_a", "etl:two.py#dag_b", "etl:one.py"} <= set(found)
