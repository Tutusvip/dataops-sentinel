"""Shared ETL test constants."""

from pathlib import Path

PENTAHO = Path(__file__).parent / "fixtures" / "etl" / "pentaho"
SQL_ROOT = Path(__file__).parent / "fixtures" / "etl" / "sql"
LAYERED = {
    "layers": [
        {"name": "raw", "schema": "raw"},
        {"name": "trusted", "schema": "trusted", "reads_from": ["raw", "trusted"]},
        {"name": "refined", "schema": "refined", "reads_from": ["trusted", "refined"]},
    ]
}
DBT_SHOP = Path(__file__).parent / "fixtures" / "etl" / "dbt" / "shop"
