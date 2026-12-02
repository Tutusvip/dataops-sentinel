"""Tiny builders for Snapshot/Profile fixtures used across the test suite."""

from __future__ import annotations

import dataclasses
from collections.abc import Iterable
from typing import Any

from sentinel.etl.model import EtlFile, EtlJob, EtlProject, EtlUnit
from sentinel.models import Column, Dependency, ForeignKey, Index, Snapshot, Table
from sentinel.profile.loader import profile_from_dict
from sentinel.profile.schema import Profile
from sentinel.rules import REGISTRY
from sentinel.rules.base import Hit

_DATA_TYPES = {
    "int2": "smallint",
    "int4": "integer",
    "int8": "bigint",
    "text": "text",
    "bool": "boolean",
    "timestamptz": "timestamp with time zone",
    "timestamp": "timestamp without time zone",
    "date": "date",
    "json": "json",
    "jsonb": "jsonb",
    "float4": "real",
    "float8": "double precision",
    "money": "money",
    "bpchar": "character(3)",
    "numeric": "numeric",
    "uuid": "uuid",
}


def col(name: str, udt: str = "text", **kw: Any) -> Column:
    return Column(name=name, data_type=_DATA_TYPES.get(udt, udt), udt_name=udt, **kw)


def table(
    fqn: str,
    *columns: Column,
    pk: Iterable[str] = ("id",),
    kind: str = "table",
    comment: str | None = "documented",
    rows: int = 0,
    partitioned: bool = False,
) -> Table:
    schema, name = fqn.split(".", 1)
    cols = columns or (col("id", "int8", nullable=False, is_identity=True),)
    return Table(
        schema=schema,
        name=name,
        kind=kind,
        columns=tuple(cols),
        primary_key=tuple(pk) if kind == "table" else (),
        comment=comment,
        row_estimate=rows,
        is_partitioned=partitioned,
    )


def view(fqn: str, *columns: Column, comment: str | None = "documented") -> Table:
    return table(fqn, *(columns or (col("id", "int8"),)), pk=(), kind="view", comment=comment)


def idx(
    table_fqn: str,
    name: str,
    *cols: str,
    unique: bool = False,
    primary: bool = False,
    partial: bool = False,
    scans: int | None = 10,
    method: str = "btree",
    constraint: bool = False,
) -> Index:
    schema, tname = table_fqn.split(".", 1)
    kind = "UNIQUE INDEX" if unique or primary else "INDEX"
    cols_sql = ", ".join(cols) if cols else "lower(name)"
    return Index(
        schema=schema,
        table=tname,
        name=name,
        columns=tuple(cols),
        is_unique=unique or primary,
        is_primary=primary,
        is_partial=partial,
        is_constraint=constraint,
        scans=scans,
        definition=f"CREATE {kind} {name} ON {table_fqn} USING {method} ({cols_sql})",
    )


def fk(
    table_fqn: str,
    columns: Iterable[str],
    ref_fqn: str,
    ref_columns: Iterable[str] = ("id",),
    name: str | None = None,
) -> ForeignKey:
    schema, tname = table_fqn.split(".", 1)
    ref_schema, ref_table = ref_fqn.split(".", 1)
    cols = tuple(columns)
    return ForeignKey(schema, tname, name or f"{tname}_{'_'.join(cols)}_fkey", cols, ref_schema, ref_table, tuple(ref_columns))


def dep(source: str, target: str) -> Dependency:
    return Dependency(source, target)


def snap(
    *tables: Table,
    indexes: Iterable[Index] = (),
    fks: Iterable[ForeignKey] = (),
    deps: Iterable[Dependency] = (),
) -> Snapshot:
    return Snapshot("testdb", tuple(tables), tuple(indexes), tuple(fks), tuple(deps))


def make_profile(data: dict[str, Any] | None = None) -> Profile:
    return profile_from_dict(data or {})


def hits(rule_id: str, snapshot: Snapshot, profile: Profile | None = None) -> list[Hit]:
    return list(REGISTRY[rule_id].check(snapshot, profile or make_profile()))


def objects(rule_id: str, snapshot: Snapshot, profile: Profile | None = None) -> set[str]:
    return {h.object_name for h in hits(rule_id, snapshot, profile)}


def bad_snapshot() -> Snapshot:
    """A small database with several planted violations (used by server/CLI tests)."""
    return snap(
        table("public.TbCliente", col("NomeCliente"), pk=()),
        table(
            "app.orders",
            col("order_id", "int4", default="nextval('app.orders_order_id_seq'::regclass)"),
            col("customer_id", "int8"),
            col("placed", "timestamp"),
            col("paid", "bool"),
            pk=("order_id",),
        ),
        table("app.customers"),
        table("app.customers_archive"),
        indexes=[idx("app.orders", "orders_status_a", "status", scans=0)],
        fks=[fk("app.orders", ("customer_id",), "app.customers")],
    )


def etl_unit(path: str = "x/unit.ktr", **kw: Any) -> EtlUnit:
    base: dict[str, Any] = {
        "kind": "pentaho_transformation",
        "name": path.rsplit("/", 1)[-1].rsplit(".", 1)[0],
        "description": "documented",
        "folder_layer": None,
    }
    return EtlUnit(path=path, **{**base, **kw})


def etl_job(path: str = "jobs/job.kjb", **kw: Any) -> EtlJob:
    base: dict[str, Any] = {"name": path.rsplit("/", 1)[-1].rsplit(".", 1)[0], "description": "documented", "folder_layer": None}
    return EtlJob(path=path, **{**base, **kw})


def etl_project(*items: EtlUnit | EtlJob, files: Iterable[EtlFile] = (), notes: Iterable[str] = ()) -> EtlProject:
    return EtlProject(
        "etl",
        tuple(i for i in items if isinstance(i, EtlUnit)),
        tuple(i for i in items if isinstance(i, EtlJob)),
        tuple(files),
        tuple(notes),
    )


def with_etl(snapshot: Snapshot, project: EtlProject) -> Snapshot:
    return dataclasses.replace(snapshot, etl=project)
