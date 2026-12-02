"""Immutable data types shared by collectors, rules, engine and store."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass
from enum import StrEnum
from functools import cached_property

from sentinel.etl.model import EtlProject


class Severity(StrEnum):
    CRITICAL = "CRITICAL"
    HIGH = "HIGH"
    MEDIUM = "MEDIUM"
    LOW = "LOW"
    INFO = "INFO"

    @property
    def rank(self) -> int:
        """0 = most severe."""
        return list(Severity).index(self)


class Category(StrEnum):
    NAM = "NAM"
    STR = "STR"
    LAY = "LAY"
    QRY = "QRY"
    DAT = "DAT"
    SEC = "SEC"
    OPS = "OPS"
    ETL = "ETL"
    CUSTOM = "CUSTOM"


@dataclass(frozen=True)
class Column:
    name: str
    data_type: str  # format_type() output, e.g. "timestamp without time zone"
    udt_name: str  # pg_type.typname, e.g. "timestamp", "int8", "bpchar", "json"
    nullable: bool = True
    default: str | None = None
    is_identity: bool = False
    comment: str | None = None


@dataclass(frozen=True)
class Table:
    schema: str
    name: str
    kind: str = "table"  # table | view | matview
    columns: tuple[Column, ...] = ()
    primary_key: tuple[str, ...] = ()
    comment: str | None = None
    row_estimate: int = 0
    is_partitioned: bool = False

    @property
    def fqn(self) -> str:
        return f"{self.schema}.{self.name}"

    def column(self, name: str) -> Column | None:
        return next((c for c in self.columns if c.name == name), None)


@dataclass(frozen=True)
class Index:
    schema: str
    table: str
    name: str
    columns: tuple[str, ...]  # empty for expression indexes
    is_unique: bool = False
    is_primary: bool = False
    is_partial: bool = False
    is_constraint: bool = False  # backs a PRIMARY KEY / UNIQUE / EXCLUDE constraint (named after it)
    scans: int | None = None
    definition: str = ""

    @property
    def table_fqn(self) -> str:
        return f"{self.schema}.{self.table}"


@dataclass(frozen=True)
class ForeignKey:
    schema: str
    table: str
    name: str
    columns: tuple[str, ...]
    ref_schema: str
    ref_table: str
    ref_columns: tuple[str, ...]

    @property
    def table_fqn(self) -> str:
        return f"{self.schema}.{self.table}"

    @property
    def ref_fqn(self) -> str:
        return f"{self.ref_schema}.{self.ref_table}"


@dataclass(frozen=True)
class Dependency:
    source: str  # fqn of the object that reads
    target: str  # fqn of the object being read


SENTINEL_MARKER = "/* sentinel */"  # leading comment on every query Sentinel sends; workload rules ignore them


@dataclass(frozen=True)
class QuerySource:
    kind: str  # view | function | workload | adhoc
    name: str
    sql: str
    calls: int | None = None
    total_ms: float | None = None
    mean_ms: float | None = None


@dataclass(frozen=True)
class Grant:
    object_fqn: str
    object_kind: str
    grantee: str  # "PUBLIC" for the empty grantee
    privileges: str  # comma separated, e.g. "SELECT,INSERT"


@dataclass(frozen=True)
class RoleInfo:
    name: str
    superuser: bool
    can_login: bool


@dataclass(frozen=True)
class TableStats:
    table_fqn: str
    live_tuples: int
    dead_tuples: int
    mods_since_analyze: int
    last_analyze: str | None


@dataclass(frozen=True)
class DataCheck:
    check: str  # not_null_candidate|duplicate_key|orphan_rows|domain|pii:email|pii:cpf|pii:card
    object_name: str
    table: str  # table fqn
    column: str  # column name or "a,b" for a natural key
    sampled_rows: int
    violations: int
    detail: str = ""


@dataclass(frozen=True)
class Snapshot:
    database: str
    tables: tuple[Table, ...] = ()
    indexes: tuple[Index, ...] = ()
    foreign_keys: tuple[ForeignKey, ...] = ()
    dependencies: tuple[Dependency, ...] = ()
    queries: tuple[QuerySource, ...] = ()
    grants: tuple[Grant, ...] = ()
    roles: tuple[RoleInfo, ...] = ()
    table_stats: tuple[TableStats, ...] = ()
    data_checks: tuple[DataCheck, ...] = ()
    notes: tuple[str, ...] = ()
    etl: EtlProject | None = None

    @cached_property
    def _by_fqn(self) -> dict[str, Table]:
        return {t.fqn: t for t in self.tables}

    @cached_property
    def indexed_leading_columns(self) -> dict[str, frozenset[str]]:
        leading: dict[str, set[str]] = {}
        for i in self.indexes:
            if i.columns and not i.is_partial:
                leading.setdefault(i.table_fqn, set()).add(i.columns[0])
        return {fqn: frozenset(cols) for fqn, cols in leading.items()}

    def table(self, fqn: str) -> Table | None:
        return self._by_fqn.get(fqn)

    def to_json(self) -> str:
        return json.dumps(asdict(self), separators=(",", ":"))

    @classmethod
    def from_json(cls, raw: str) -> Snapshot:
        d = json.loads(raw)
        return cls(
            database=d["database"],
            tables=tuple(
                Table(
                    **{
                        **t,
                        "columns": tuple(Column(**c) for c in t["columns"]),
                        "primary_key": tuple(t["primary_key"]),
                    }
                )
                for t in d["tables"]
            ),
            indexes=tuple(Index(**{**i, "columns": tuple(i["columns"])}) for i in d["indexes"]),
            foreign_keys=tuple(
                ForeignKey(**{**f, "columns": tuple(f["columns"]), "ref_columns": tuple(f["ref_columns"])})
                for f in d["foreign_keys"]
            ),
            dependencies=tuple(Dependency(**x) for x in d["dependencies"]),
            queries=tuple(QuerySource(**q) for q in d.get("queries", [])),
            grants=tuple(Grant(**g) for g in d.get("grants", [])),
            roles=tuple(RoleInfo(**r) for r in d.get("roles", [])),
            table_stats=tuple(TableStats(**s) for s in d.get("table_stats", [])),
            data_checks=tuple(DataCheck(**c) for c in d.get("data_checks", [])),
            notes=tuple(d.get("notes", [])),
            etl=EtlProject.from_dict(d["etl"]) if d.get("etl") else None,
        )


@dataclass(frozen=True)
class Finding:
    rule_id: str
    category: Category
    severity: Severity
    object_type: str
    object_name: str
    message: str
    fix_sql: str | None = None

    @property
    def fingerprint(self) -> str:
        return hashlib.sha1(f"{self.rule_id}|{self.object_name}".encode()).hexdigest()[:16]
