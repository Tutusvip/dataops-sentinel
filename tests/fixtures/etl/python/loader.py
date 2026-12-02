"""Carrega vendas do CSV para trusted."""
import pandas as pd
from sqlalchemy import create_engine, text

engine = create_engine("postgresql://etl:s3cr3t-pw@db.example.com:5432/warehouse")
SQL_LOAD = "INSERT INTO trusted.vendas SELECT * FROM raw.vendas"


def run() -> None:
    with engine.begin() as conn:
        conn.execute(text("TRUNCATE trusted.vendas"))
        conn.execute(text(SQL_LOAD))
    pd.read_sql("SELECT id FROM raw.clientes", engine)
