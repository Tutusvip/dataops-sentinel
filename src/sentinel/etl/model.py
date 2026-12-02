"""Tool-neutral intermediate representation of an ETL project. Pure data: no I/O."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any


@dataclass(frozen=True)
class EtlConnection:
    name: str
    kind: str
    host: str
    database: str
    has_stored_password: bool
    uses_variables: bool


@dataclass(frozen=True)
class EtlStatement:
    sql: str
    origin: str
    role: str  # source | exec | script


@dataclass(frozen=True)
class EtlWrite:
    table: str
    mode: str  # truncate_insert|insert|upsert|update|delete|merge|truncate|unknown
    origin: str


@dataclass(frozen=True)
class EtlStep:
    name: str
    type: str
    enabled: bool  # reserved for ETL C/D
    connected: bool
    options: tuple[tuple[str, str], ...] = ()
    has_error_handling: bool = False

    def option(self, key: str, default: str = "") -> str:
        return next((v for k, v in self.options if k == key), default)


@dataclass(frozen=True)
class EtlUnit:
    path: str
    kind: str
    name: str
    description: str
    folder_layer: str | None
    steps: tuple[EtlStep, ...] = ()
    connections: tuple[EtlConnection, ...] = ()
    reads: tuple[str, ...] = ()
    writes: tuple[EtlWrite, ...] = ()
    statements: tuple[EtlStatement, ...] = ()
    disabled_hops: tuple[tuple[str, str], ...] = ()
    notes: tuple[str, ...] = ()  # reader remarks the scan copies to the project notes as "<path> <note>"
    defines: tuple[str, ...] = ()  # objects the unit creates without loading data (e.g. dbt views)


@dataclass(frozen=True)
class EtlJobEntry:
    name: str
    type: str  # job|transformation|sql|mail|start|other
    target: str
    resolved_path: str | None
    enabled: bool = True  # reserved for ETL C/D


@dataclass(frozen=True)
class EtlHop:
    source: str
    target: str
    condition: str  # success|failure|always
    enabled: bool


@dataclass(frozen=True)
class EtlJob:
    path: str
    name: str
    description: str
    folder_layer: str | None
    entries: tuple[EtlJobEntry, ...] = ()
    hops: tuple[EtlHop, ...] = ()
    has_logging: bool = False
    parameters: tuple[str, ...] = ()
    connections: tuple[EtlConnection, ...] = ()
    kind: str = "pentaho"  # pentaho | airflow
    on_failure: bool = False  # airflow: DAG or default_args sets on_failure_callback / email_on_failure=True


@dataclass(frozen=True)
class EtlFile:
    path: str
    size: int
    obsolete: bool
    reader: str | None


def _unit_from_dict(u: dict[str, Any]) -> EtlUnit:
    return EtlUnit(
        **{
            **u,
            "steps": tuple(EtlStep(**{**s, "options": tuple((k, v) for k, v in s["options"])}) for s in u["steps"]),
            "connections": tuple(EtlConnection(**c) for c in u["connections"]),
            "reads": tuple(u["reads"]),
            "writes": tuple(EtlWrite(**w) for w in u["writes"]),
            "statements": tuple(EtlStatement(**s) for s in u["statements"]),
            "disabled_hops": tuple((a, b) for a, b in u.get("disabled_hops", [])),
            "notes": tuple(u.get("notes", ())),
            "defines": tuple(u.get("defines", ())),
        }
    )


def _job_from_dict(j: dict[str, Any]) -> EtlJob:
    return EtlJob(
        **{
            **j,
            "entries": tuple(EtlJobEntry(**e) for e in j["entries"]),
            "hops": tuple(EtlHop(**h) for h in j["hops"]),
            "parameters": tuple(j["parameters"]),
            "connections": tuple(EtlConnection(**c) for c in j["connections"]),
        }
    )


@dataclass(frozen=True)
class EtlProject:
    root: str
    units: tuple[EtlUnit, ...] = ()
    jobs: tuple[EtlJob, ...] = ()
    files: tuple[EtlFile, ...] = ()
    notes: tuple[str, ...] = ()

    def unit(self, path: str) -> EtlUnit | None:
        return next((u for u in self.units if u.path == path), None)

    def job(self, path: str) -> EtlJob | None:
        return next((j for j in self.jobs if j.path == path), None)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> EtlProject:
        return cls(
            root=d["root"],
            units=tuple(_unit_from_dict(u) for u in d.get("units", [])),
            jobs=tuple(_job_from_dict(j) for j in d.get("jobs", [])),
            files=tuple(EtlFile(**f) for f in d.get("files", [])),
            notes=tuple(d.get("notes", [])),
        )
