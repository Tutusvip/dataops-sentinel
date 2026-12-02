from airflow import DAG
from airflow.providers.common.sql.operators.sql import SQLExecuteQueryOperator

with DAG(dag_id="orders_daily", description="Carga diaria de pedidos") as dag:
    extract = SQLExecuteQueryOperator(task_id="extract", sql="INSERT INTO trusted.pedidos SELECT * FROM raw.pedidos")
    clean = SQLExecuteQueryOperator(task_id="clean", sql="DELETE FROM trusted.pedidos WHERE id IS NULL")
    left = SQLExecuteQueryOperator(task_id="left", sql="SELECT 1")
    right = SQLExecuteQueryOperator(task_id="right", sql="SELECT 2")
    publish = SQLExecuteQueryOperator(task_id="publish", sql="templates/publish.sql")
    extract >> clean >> [left, right] >> publish
