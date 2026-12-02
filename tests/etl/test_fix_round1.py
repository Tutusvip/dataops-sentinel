"""Regression tests for the final-review fix wave: robustness, password redaction, dbt/Airflow semantics."""

from __future__ import annotations

import json
import warnings
from pathlib import Path

import pytest
from factories import hits, make_profile, objects, snap

from sentinel.etl import attach_etl
from sentinel.etl.model import EtlJob, EtlProject
from sentinel.etl.redact import redact_sql
from sentinel.etl.scan import scan
from sentinel.formatting import format_etl_object


def put(root: Path, rel: str, text: str) -> Path:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    return p


def dbt(tmp_path: Path, files: dict[str, str], project_yml: str = "name: shop\nmodel-paths: [models]\n"):
    put(tmp_path, "dbt_project.yml", project_yml)
    for rel, text in files.items():
        put(tmp_path, rel, text)
    return scan(tmp_path, make_profile())


# 1. wrong-shaped YAML
@pytest.mark.parametrize(
    "yml",
    [
        "sources: 5\n",
        "sources:\n  - name: s\n    tables: 7\n",
        "models: {a: 1}\n",
        "models: [1, 2, text]\n",
        "sources: [1, {name: s, tables: [3, x]}]\n",
    ],
)
def test_wrong_shaped_yaml_does_not_crash(tmp_path: Path, yml: str) -> None:
    p = dbt(tmp_path, {"models/schema.yml": yml, "models/a.sql": "select 1 as x"})
    assert p.unit("models/a.sql") is not None
    assert any("models/schema.yml" in n for n in p.notes)


# 2. deep nesting
def test_deeply_nested_yaml(tmp_path: Path) -> None:
    deep = "[" * 20000 + "]" * 20000
    p = dbt(
        tmp_path,
        {"models/schema.yml": f"models: {deep}\n", "models/a.sql": "select 1 as x"},
        project_yml=f"name: shop\nmodel-paths: {deep}\n",
    )
    assert any("nested" in n for n in p.notes)
    assert p.unit("models/a.sql") is not None  # default model paths


# 3. long chains
def chain_dag(n: int) -> str:
    ops = "\n".join(f"    t{i} = EmptyOperator(task_id='t{i}')" for i in range(n))
    return "from airflow import DAG\nwith DAG('big') as dag:\n" + ops + "\n    " + " >> ".join(f"t{i}" for i in range(n)) + "\n"


def test_900_task_chain(tmp_path: Path) -> None:
    put(tmp_path, "dag.py", chain_dag(900))
    job = scan(tmp_path, make_profile()).job("dag.py")
    assert job is not None and len(job.entries) == 900 and len(job.hops) == 899


def test_3000_task_chain_does_not_crash(tmp_path: Path) -> None:
    put(tmp_path, "dag.py", chain_dag(3000))
    p = scan(tmp_path, make_profile())
    assert p.job("dag.py") is not None or any("python unparseable" in n for n in p.notes)


def test_deep_ast_is_unparseable_note(tmp_path: Path) -> None:
    put(tmp_path, "deep.py", "x = " + "(" * 400 + "1" + ")" * 400 + "\ny = " + "-" * 5000 + "1\n")
    p = scan(tmp_path, make_profile())
    assert any("deep.py python unparseable" in n for n in p.notes)


# 4. password redaction
def test_redact_helper() -> None:
    assert "hunter2" not in redact_sql("ALTER ROLE etl PASSWORD 'hunter2'")
    assert "hunter2" not in redact_sql("CREATE ROLE a ENCRYPTED PASSWORD 'hun''ter2' LOGIN")
    assert "ter2" not in redact_sql("alter role a password 'hun''ter2'")
    assert "hunter2" not in redact_sql("select * from dblink('host=h password=hunter2 dbname=d', 'select 1')")
    assert "hunter2" not in redact_sql("select * from dblink('host=h password=''hunter2'' dbname=d', 'q')")
    assert "hunter2" not in redact_sql("select dblink_connect('postgres://u:hunter2@h/db')")
    assert "dbname=d" in redact_sql("host=h password=x dbname=d")
    assert redact_sql("select 1") == "select 1"


def test_password_never_in_snapshot_or_format(tmp_path: Path) -> None:
    put(tmp_path, "etl/roles.sql", "ALTER ROLE etl PASSWORD 'hunter2';\nselect * from dblink('host=h password=hunter2', 'select 1') as t(a int);\n")
    put(tmp_path, "etl/job.py", "def f(c):\n    c.execute(\"ALTER ROLE etl PASSWORD 'hunter2'\")\n")
    put(
        tmp_path,
        "etl/m.ktr",
        "<transformation><info><name>t</name></info><step><name>Run</name><type>ExecSQL</type>"
        "<sql>ALTER ROLE etl PASSWORD 'hunter2'</sql></step></transformation>",
    )
    put(tmp_path, "dbt_project.yml", "name: shop\n")
    put(tmp_path, "models/a.sql", "select 1 as x -- ALTER ROLE e PASSWORD 'hunter2'\n")
    p = scan(tmp_path, make_profile())
    assert p.units
    assert "hunter2" not in json.dumps(p.to_dict())
    for u in p.units:
        assert "hunter2" not in format_etl_object(p, u.path)


# 5. dbt claims only models
def test_non_model_sql_in_dbt_project_is_not_a_unit(tmp_path: Path) -> None:
    p = dbt(
        tmp_path,
        {
            "models/a.sql": "select 1 as x",
            "macros/m.sql": "{% macro m() %}select 1{% endmacro %}",
            "analyses/an.sql": "select * from raw.t",
            "tests/t.sql": "select * from raw.t",
            "snapshots/s.sql": "select * from raw.t",
        },
    )
    assert [u.path for u in p.units] == ["models/a.sql"]
    assert {f.path for f in p.files} >= {"macros/m.sql", "analyses/an.sql", "tests/t.sql", "snapshots/s.sql"}


# 6. Airflow error path
def dag_src(extra: str = "") -> str:
    return f"from airflow import DAG\nwith DAG('d'{extra}) as dag:\n    a = EmptyOperator(task_id='a')\n"


def project_of(tmp_path: Path, src: str):
    put(tmp_path, "d.py", src)
    return scan(tmp_path, make_profile())


def test_airflow_error_path_signal(tmp_path: Path) -> None:
    p = project_of(tmp_path, dag_src())
    job = p.job("d.py")
    assert job.kind == "airflow" and not job.on_failure
    (h,) = hits("ETL_NO_ERROR_PATH", attach_etl(snap(), make_profile(), tmp_path))
    assert "on_failure_callback" in h.message and "failure hop" not in h.message
    assert "on_failure_callback" in h.fix_sql


@pytest.mark.parametrize(
    "extra",
    [
        ", on_failure_callback=notify",
        ", default_args={'email_on_failure': True}",
        ", default_args={'on_failure_callback': notify, 'retries': 1}",
    ],
)
def test_airflow_with_error_signal(tmp_path: Path, extra: str) -> None:
    p = project_of(tmp_path, dag_src(extra))
    assert p.job("d.py").on_failure
    assert objects("ETL_NO_ERROR_PATH", attach_etl(snap(), make_profile(), tmp_path)) == set()


def test_airflow_email_on_failure_false_does_not_count(tmp_path: Path) -> None:
    p = project_of(tmp_path, dag_src(", default_args={'email_on_failure': False}"))
    assert not p.job("d.py").on_failure


def test_job_kind_roundtrip_default() -> None:
    j = EtlJob("a.kjb", "a", "", None)
    assert j.kind == "pentaho" and not j.on_failure
    job_dict = EtlProject("r", jobs=(j,)).to_dict()["jobs"][0]
    old = {"root": "r", "jobs": [{k: v for k, v in job_dict.items() if k not in ("kind", "on_failure")}]}
    assert EtlProject.from_dict(old).jobs[0].kind == "pentaho"


# 7. Jinja
def test_ref_kwargs_and_unknown_expressions(tmp_path: Path) -> None:
    p = dbt(
        tmp_path,
        {
            "models/b.sql": "select 1 as id",
            "models/a.sql": "select * from {{ ref('b', v=2) }} join {{ var('x') }}.orders o on true join {{ var('t') }}",
        },
    )
    reads = p.unit("models/a.sql").reads
    assert reads == ("b",) and not any("null" in r.lower() for r in reads)


# 8. config
def test_enabled_false_and_models_level_plus_config(tmp_path: Path) -> None:
    yml = "name: shop\nmodels:\n  +materialized: table\n  shop:\n    skip:\n      +enabled: false\n"
    p = dbt(
        tmp_path,
        {
            "models/a.sql": "select 1 as x",
            "models/skip/o.sql": "select 1 as x",
            "models/c.sql": "{{ config(enabled=false) }} select 1 as x",
            "models/d.yml": "models:\n  - name: e\n    config: {enabled: false}\n",
            "models/e.sql": "select 1 as x",
        },
        project_yml=yml,
    )
    assert [u.path for u in p.units] == ["models/a.sql"]
    assert p.unit("models/a.sql").writes[0].mode == "truncate_insert"  # table from the models-level +materialized


# 9. connection keywords
@pytest.mark.parametrize("kw", ["dsn", "conninfo", "url"])
def test_connection_keyword_literals(tmp_path: Path, kw: str) -> None:
    value = "postgresql://u:pw9@h1/db1" if kw == "url" else "host=h1 dbname=db1 password=pw9"
    put(tmp_path, "c.py", f"import x\nc = x.connect({kw}={value!r})\n")
    p = scan(tmp_path, make_profile())
    (conn,) = p.unit("c.py").connections
    assert (conn.host, conn.database, conn.has_stored_password) == ("h1", "db1", True)
    assert "pw9" not in json.dumps(p.to_dict())


# 10. several DAGs per file
def test_multiple_dags_in_one_file(tmp_path: Path) -> None:
    src = (
        "from airflow import DAG\n"
        "with DAG('one') as d1:\n    a = X(task_id='a')\n    b = X(task_id='b')\n    a >> b\n"
        "with DAG('two', on_failure_callback=cb) as d2:\n    c = X(task_id='c')\n"
    )
    p = project_of(tmp_path, src)
    jobs = {j.name: j for j in p.jobs}
    assert set(jobs) == {"one", "two"}
    assert [e.name for e in jobs["one"].entries] == ["a", "b"] and len(jobs["one"].hops) == 1
    assert [e.name for e in jobs["two"].entries] == ["c"]
    assert jobs["two"].on_failure and not jobs["one"].on_failure


def test_dynamic_dag_id_note(tmp_path: Path) -> None:
    src = "from airflow import DAG\nfor n in names:\n    with DAG(f'dag_{n}') as d:\n        a = X(task_id='a')\n"
    p = project_of(tmp_path, src)
    assert any("dynamic DAG id not analyzed" in n for n in p.notes)


# 11. warnings
def test_syntax_warnings_are_silenced(tmp_path: Path) -> None:
    put(tmp_path, "w.py", "x = '\\d'\nimport x\nx.execute('select 1')\n")
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        scan(tmp_path, make_profile())


# 12. README
def test_readme_lists_venv() -> None:
    assert "`venv`" in (Path(__file__).parents[2] / "README.md").read_text(encoding="utf-8")
