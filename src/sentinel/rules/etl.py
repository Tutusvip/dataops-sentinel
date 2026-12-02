"""ETL_* rules: security, robustness and organization of ETL files. Pure over `snap.etl`; no database needed."""

from __future__ import annotations

import posixpath
import re
from collections import Counter
from collections.abc import Iterator

from sentinel.etl.model import EtlConnection, EtlJob, EtlProject, EtlStep, EtlUnit
from sentinel.models import Category, Severity, Snapshot, Table
from sentinel.profile.schema import Layer, Profile
from sentinel.rules.base import Hit, rule
from sentinel.rules.layers import layer_of
from sentinel.sql.analysis import referenced_tables, written_tables

_OUTPUT_TYPES = ("TableOutput", "InsertUpdate", "Update", "Delete")
_ABSOLUTE = re.compile(r"^[A-Za-z]:[\\/]|^/|^\\\\|^file:")
_PLAIN_GENERIC = re.compile(r"^[A-Za-z]+[\s_-]+\d+$")
_CALL = re.compile(r"^\s*CALL\s+([\w.\"]+)", re.IGNORECASE)
_LOCAL_HOSTS = ("localhost", "127.0.0.1")
_FILE_EXTENSIONS = (".ktr", ".kjb", ".sql")
_DIR_VAR = "${Internal.Entry.Current.Directory}"


def _project(snap: Snapshot) -> EtlProject | None:
    return snap.etl


def _connections(project: EtlProject) -> Iterator[tuple[str, EtlConnection]]:
    for item in (*project.units, *project.jobs):
        for conn in item.connections:
            yield item.path, conn


def _steps(project: EtlProject) -> Iterator[tuple[EtlUnit, EtlStep]]:
    for unit in project.units:
        for step in unit.steps:
            yield unit, step


def _obj(path: str, name: str) -> str:
    return f"etl:{path}#{name}"


@rule(
    "ETL_STORED_PASSWORD",
    Category.ETL,
    Severity.HIGH,
    "Passwords saved in ETL files use reversible encryption; anyone with the file can recover them.",
)
def stored_password(snap: Snapshot, profile: Profile) -> Iterator[Hit]:
    if (project := _project(snap)) is None:
        return
    for path, conn in _connections(project):
        if conn.has_stored_password:
            yield Hit(
                "etl_connection",
                _obj(path, conn.name),
                "connection stores a password in the file (Kettle encryption is reversible)",
                "-- move credentials to kettle.properties/variables or JNDI and clear the password field",
            )


@rule(
    "ETL_HARDCODED_HOST",
    Category.ETL,
    Severity.MEDIUM,
    "A host written into the file breaks when environments change and leaks infrastructure details.",
)
def hardcoded_host(snap: Snapshot, profile: Profile) -> Iterator[Hit]:
    if (project := _project(snap)) is None:
        return
    for path, conn in _connections(project):
        host = conn.host.strip()
        if host and "${" not in host and host.lower() not in _LOCAL_HOSTS:
            yield Hit(
                "etl_connection",
                _obj(path, conn.name),
                f"connection host is hard-coded ({conn.kind} {host})",
                "-- use a variable such as ${DB_HOST} defined in kettle.properties",
            )


@rule(
    "ETL_POSITIONAL_MAPPING",
    Category.ETL,
    Severity.MEDIUM,
    "Loading by column position silently writes wrong data when the target columns are reordered.",
)
def positional_mapping(snap: Snapshot, profile: Profile) -> Iterator[Hit]:
    if (project := _project(snap)) is None:
        return
    for unit, step in _steps(project):
        if step.type == "TableOutput" and step.option("specify_fields").upper() == "N":
            yield Hit(
                "etl_step",
                _obj(unit.path, step.name),
                "table output maps fields by position; a column reorder silently loads wrong data",
                "-- enable 'Specify database fields' and map each stream field to its column",
            )


@rule(
    "ETL_SMALL_COMMIT",
    Category.ETL,
    Severity.LOW,
    "A tiny commit size makes bulk loads slow because every few rows pay a full transaction commit.",
)
def small_commit(snap: Snapshot, profile: Profile) -> Iterator[Hit]:
    if (project := _project(snap)) is None:
        return
    minimum = profile.etl.min_commit_size
    for unit, step in _steps(project):
        raw = step.option("commit").strip()
        if step.type in _OUTPUT_TYPES and raw.isdigit() and int(raw) < minimum:
            yield Hit(
                "etl_step",
                _obj(unit.path, step.name),
                f"commit size {int(raw)} (< {minimum}) slows bulk loads",
                f"-- raise the commit size to at least {minimum}",
            )


@rule(
    "ETL_FULL_RELOAD",
    Category.ETL,
    Severity.LOW,
    "Truncate-and-insert reloads rewrite the whole table on every run; large tables need incremental loads.",
)
def full_reload(snap: Snapshot, profile: Profile) -> Iterator[Hit]:
    if (project := _project(snap)) is None:
        return
    limit = profile.etl.full_reload_max_rows
    for unit in project.units:
        if unit.kind == "dbt_model":
            continue  # rebuilding a table is the dbt contract; incremental is the fix only for large tables
        for write in unit.writes:
            if write.mode != "truncate_insert":
                continue
            message = f"{write.table} is fully reloaded (truncate + insert)"
            table = snap.table(write.table)
            if table is not None and table.row_estimate >= limit:
                message += f"; ~{table.row_estimate} rows: consider incremental loads"
            yield Hit("etl_write", _obj(unit.path, write.origin), message, None)


@rule(
    "ETL_NO_ERROR_PATH",
    Category.ETL,
    Severity.MEDIUM,
    "A job with no failure hop and no mail entry stops silently when a step fails; nobody is told.",
)
def no_error_path(snap: Snapshot, profile: Profile) -> Iterator[Hit]:
    if (project := _project(snap)) is None:
        return
    for job in project.jobs:
        if job.kind == "airflow":
            if not job.on_failure:
                yield Hit(
                    "etl_job",
                    f"etl:{job.path}",
                    "DAG has no on_failure_callback/email_on_failure; a failing task goes unnoticed",
                    "# set on_failure_callback (or email_on_failure=True) in the DAG or its default_args",
                )
            continue
        has_failure = any(h.condition == "failure" for h in job.hops)
        has_mail = any(e.type == "mail" for e in job.entries)
        if not has_failure and not has_mail:
            yield Hit(
                "etl_job",
                f"etl:{job.path}",
                "job has no failure path or notification; a failing step stops the chain silently",
                "-- add a failure hop to a mail entry (or an abort with a log message)",
            )


@rule(
    "ETL_NO_LOGGING",
    Category.ETL,
    Severity.LOW,
    "Without a log table there is no history of runs, durations or failures to audit.",
)
def no_logging(snap: Snapshot, profile: Profile) -> Iterator[Hit]:
    if (project := _project(snap)) is None:
        return
    for job in project.jobs:
        if not job.has_logging:
            yield Hit(
                "etl_job",
                f"etl:{job.path}",
                "job does not log runs to a log table",
                "-- configure Job settings > Logging with a log connection and table",
            )


def is_absolute_target(target: str) -> bool:
    return bool(_ABSOLUTE.match(target))


def _relative_fix(job_path: str, resolved: str | None) -> str:
    if resolved is None:
        return f"{_DIR_VAR}/<relative path>"
    rel = posixpath.relpath(resolved, posixpath.dirname(job_path) or ".")
    return f"{_DIR_VAR}/{rel}"


@rule(
    "ETL_ABSOLUTE_PATH",
    Category.ETL,
    Severity.MEDIUM,
    "Absolute paths tie the job to one machine; relative references keep the project portable.",
)
def absolute_path(snap: Snapshot, profile: Profile) -> Iterator[Hit]:
    if (project := _project(snap)) is None:
        return
    for job in project.jobs:
        for entry in job.entries:
            if entry.type in ("job", "transformation") and is_absolute_target(entry.target):
                yield Hit(
                    "etl_job_entry",
                    _obj(job.path, entry.name),
                    f"entry '{entry.name}' uses an absolute path",
                    _relative_fix(job.path, entry.resolved_path),
                )


@rule(
    "ETL_BROKEN_REFERENCE",
    Category.ETL,
    Severity.HIGH,
    "A job entry pointing to a file that is not in the ETL folder fails at run time.",
)
def broken_reference(snap: Snapshot, profile: Profile) -> Iterator[Hit]:
    if (project := _project(snap)) is None:
        return
    for job in project.jobs:
        for entry in job.entries:
            if entry.type in ("job", "transformation") and entry.resolved_path is None:
                yield Hit(
                    "etl_job_entry",
                    _obj(job.path, entry.name),
                    f"entry '{entry.name}' points to a file that is not in the ETL folder",
                    None,
                )


@rule(
    "ETL_ORPHAN_STEP",
    Category.ETL,
    Severity.MEDIUM,
    "A step that no hop connects never receives or sends rows; it is dead code that confuses readers.",
)
def orphan_step(snap: Snapshot, profile: Profile) -> Iterator[Hit]:
    if (project := _project(snap)) is None:
        return
    for unit, step in _steps(project):
        if not step.connected:
            yield Hit(
                "etl_step",
                _obj(unit.path, step.name),
                "step is not connected by any hop (dead code)",
                "-- connect the step or delete it",
            )


@rule(
    "ETL_DISABLED_HOP",
    Category.ETL,
    Severity.LOW,
    "A disabled hop cuts part of the flow so that it never runs, usually a forgotten debugging change.",
)
def disabled_hop(snap: Snapshot, profile: Profile) -> Iterator[Hit]:
    if (project := _project(snap)) is None:
        return
    message = "hop is disabled (part of the flow never runs)"
    for unit in project.units:
        for src, dst in unit.disabled_hops:
            yield Hit("etl_hop", _obj(unit.path, f"{src} -> {dst}"), message, None)
    for job in project.jobs:
        for hop in job.hops:
            if not hop.enabled:
                yield Hit("etl_hop", _obj(job.path, f"{hop.source} -> {hop.target}"), message, None)


_NOTE = re.compile(r"^(?P<path>.+) skipped \((?P<exc>[^()]+)\)$")


@rule(
    "ETL_UNPARSEABLE_FILE",
    Category.ETL,
    Severity.INFO,
    "A file the scanner could not read is not audited at all; fix or exclude it.",
)
def unparseable_file(snap: Snapshot, profile: Profile) -> Iterator[Hit]:
    if (project := _project(snap)) is None:
        return
    for note in project.notes:
        if m := _NOTE.match(note):
            yield Hit("etl_file", f"etl:{m['path']}", f"file skipped ({m['exc']})", None)


def _type_pattern(step_type: str) -> str:
    words = re.findall(r"[A-Z]+(?![a-z])|[A-Z]?[a-z0-9]+", step_type)
    return "^" + " ?".join(re.escape(w) for w in words) + r" ?\d*$"


def _bare(table: str) -> str:
    return table.rsplit(".", 1)[-1].strip().strip('"').lower()


def _names_a_table(unit: EtlUnit, step: EtlStep) -> bool:
    name = step.name.strip().lower()
    sql = step.option("sql")
    tables = list(referenced_tables(sql)) if sql else []
    tables += [w.table for w in unit.writes if w.origin == step.name]
    if step.option("table"):
        tables.append(step.option("table"))
    return any(_bare(t) == name for t in tables)


def is_generic_step(unit: EtlUnit, step: EtlStep, profile: Profile) -> bool:
    name = step.name.strip()
    if _names_a_table(unit, step):
        return False
    if _PLAIN_GENERIC.match(name) or re.match(_type_pattern(step.type), name, re.IGNORECASE):
        return True
    return any(re.search(p, name, re.IGNORECASE) for p in profile.etl.generic_step_patterns)


def _first_table(sql: str) -> str | None:
    tables = sorted(referenced_tables(sql))
    return tables[0] if tables else None


def suggest_step_name(unit: EtlUnit, step: EtlStep) -> str | None:
    """A descriptive replacement name (`Ler <table>`, `Gravar <table>`, `Executar <proc>`) or None."""
    if step.type == "TableInput":
        table = _first_table(step.option("sql"))
        return f"Ler {table}" if table else None
    if step.type in _OUTPUT_TYPES:
        write = next((w.table for w in unit.writes if w.origin == step.name), None)
        if write is None:
            schema, name = step.option("schema"), step.option("table")
            write = f"{schema}.{name}" if schema and name else name
        return f"Gravar {write}" if write else None
    if step.type == "ExecSQL" and (m := _CALL.match(step.option("sql"))):
        return f"Executar {m.group(1)}"
    return None


def _suggest(unit: EtlUnit, step: EtlStep) -> str | None:
    name = suggest_step_name(unit, step)
    return f"-- suggested name: {name}" if name else None


@rule(
    "ETL_GENERIC_STEP_NAME",
    Category.ETL,
    Severity.LOW,
    "Names like 'Table input 2' hide what a step does; descriptive names make flows readable.",
)
def generic_step_name(snap: Snapshot, profile: Profile) -> Iterator[Hit]:
    if (project := _project(snap)) is None:
        return
    for unit, step in _steps(project):
        if is_generic_step(unit, step, profile):
            yield Hit("etl_step", _obj(unit.path, step.name), "generic step name; say what it does", _suggest(unit, step))


def _basename(path: str) -> str:
    return path.rsplit("/", 1)[-1]


def _stem(path: str) -> str:
    return _basename(path).rsplit(".", 1)[0]


@rule(
    "ETL_FILE_NAMING",
    Category.ETL,
    Severity.LOW,
    "Inconsistent file names make the ETL tree hard to search and hide which files belong together.",
)
def file_naming(snap: Snapshot, profile: Profile) -> Iterator[Hit]:
    if (project := _project(snap)) is None:
        return
    files = [f.path for f in project.files if not f.obsolete and f.path.lower().endswith(_FILE_EXTENSIONS)]
    pattern = profile.etl.file_name_pattern
    if pattern:
        for path in files:
            if not re.fullmatch(pattern, _basename(path)):
                yield Hit("etl_file", f"etl:{path}", f"file name does not match {pattern}", None)
        return
    tokens = {p: [t for t in re.split(r"[_\-. ]", _stem(p)) if t] for p in files}
    spellings: dict[str, Counter[str]] = {}
    for toks in tokens.values():
        for token in set(toks):
            spellings.setdefault(token.lower(), Counter())[token] += 1
    for path in files:
        for token in tokens[path]:
            counts = spellings[token.lower()]
            if len(counts) < 2:
                continue
            ranked = counts.most_common()
            if ranked[0][1] == ranked[1][1]:
                continue  # tie: no majority
            majority = ranked[0][0]
            if token != majority:
                yield Hit("etl_file", f"etl:{path}", f"'{token}' spelled differently from most files ('{majority}')", None)
                break


@rule(
    "ETL_OBSOLETE_IN_TREE",
    Category.ETL,
    Severity.LOW,
    "Backup and obsolete folders inside the active ETL tree get edited or run by mistake.",
)
def obsolete_in_tree(snap: Snapshot, profile: Profile) -> Iterator[Hit]:
    if (project := _project(snap)) is None:
        return
    patterns = [p.lower() for p in profile.etl.obsolete_dir_patterns]
    counts: Counter[str] = Counter()
    for f in project.files:
        if not f.obsolete:
            continue
        segments = f.path.split("/")[:-1]
        for i, seg in enumerate(segments):
            if any(p in seg.lower() for p in patterns):
                counts["/".join(segments[: i + 1])] += 1
                break
    for folder, n in sorted(counts.items()):
        yield Hit(
            "etl_folder",
            f"etl:{folder}/",
            f"{n} file(s) in an obsolete/backup folder inside the active ETL tree",
            "-- move to archive_dir or version control",
        )


@rule(
    "ETL_MISSING_DESCRIPTION",
    Category.ETL,
    Severity.INFO,
    "Transformations and jobs without a description leave no hint of their purpose for the next person.",
)
def missing_description(snap: Snapshot, profile: Profile) -> Iterator[Hit]:
    if (project := _project(snap)) is None:
        return
    for unit in project.units:
        if unit.kind == "pentaho_transformation" and not unit.description.strip():
            yield Hit("etl_unit", f"etl:{unit.path}", "transformation has no description", None)
        elif unit.kind == "dbt_model" and not unit.description.strip():
            yield Hit("etl_unit", f"etl:{unit.path}", "dbt model has no description", None)
    for job in project.jobs:
        if not job.description.strip():
            yield Hit("etl_job", f"etl:{job.path}", "job has no description", None)


# --- layers, load contract and database cross-checks ---


def _is_variable(table: str) -> bool:
    return "${" in table


def _find_table(snap: Snapshot, table: str) -> Table | None:
    """Case-insensitive catalog lookup; an unqualified name matches only when it is unique."""
    wanted = table.lower()
    if "." in wanted:
        return next((t for t in snap.tables if t.fqn.lower() == wanted), None)
    found = [t for t in snap.tables if t.name.lower() == wanted]
    return found[0] if len(found) == 1 else None


def _table_layer(table: str, snap: Snapshot, profile: Profile) -> Layer | None:
    if _is_variable(table):
        return None
    found = _find_table(snap, table)
    if found is not None:
        return layer_of(found.schema, found.name, profile.layers)
    if "." not in table:
        return None
    schema = table.split(".", 1)[0].lower()
    for layer in profile.layers:
        if (layer.db_schema if layer.db_schema is not None else layer.name).lower() == schema:
            return layer
    return None


def _unit_layer(unit: EtlUnit, snap: Snapshot, profile: Profile) -> Layer | None:
    return next((lay for w in unit.writes if (lay := _table_layer(w.table, snap, profile)) is not None), None)


@rule(
    "ETL_LAYER_FOLDER_MISMATCH",
    Category.ETL,
    Severity.MEDIUM,
    "A file kept in one layer's folder that loads another layer's table hides where the data really lands.",
)
def layer_folder_mismatch(snap: Snapshot, profile: Profile) -> Iterator[Hit]:
    if (project := _project(snap)) is None:
        return
    for unit in project.units:
        if unit.folder_layer is None:
            continue
        for write in unit.writes:
            layer = _table_layer(write.table, snap, profile)
            if layer is not None and layer.name != unit.folder_layer:
                yield Hit(
                    "etl_write",
                    _obj(unit.path, write.origin),
                    f"file in {unit.folder_layer} folder writes {write.table} ({layer.name} layer)",
                    None,
                )


@rule(
    "ETL_LAYER_READ_DIRECTION",
    Category.ETL,
    Severity.HIGH,
    "A load may only read from the layers its own layer allows; other reads create hidden coupling.",
)
def layer_read_direction(snap: Snapshot, profile: Profile) -> Iterator[Hit]:
    if (project := _project(snap)) is None:
        return
    for unit in project.units:
        own = _unit_layer(unit, snap, profile)
        if own is None:
            continue
        allowed = ", ".join(own.reads_from) or "sources only"
        for table in unit.reads:
            layer = _table_layer(table, snap, profile)
            if layer is not None and layer.name not in own.reads_from:
                yield Hit(
                    "etl_read",
                    f"etl:{unit.path}#reads {table}",
                    f"{own.name} load reads {table} ({layer.name} layer); allowed: {allowed}",
                    None,
                )


def _visit_order(job: EtlJob) -> list[str]:
    nexts: dict[str, list[str]] = {}
    for hop in job.hops:
        if hop.enabled and hop.condition in ("always", "success"):
            nexts.setdefault(hop.source, []).append(hop.target)
    order: list[str] = []
    seen: set[str] = set()
    queue = [e.name for e in job.entries if e.type == "start"] or ["Start"]
    while queue:
        name = queue.pop(0)
        if name in seen:
            continue
        seen.add(name)
        order.append(name)
        queue.extend(nexts.get(name, []))
    return order


@rule(
    "ETL_JOB_ORDER",
    Category.ETL,
    Severity.MEDIUM,
    "A job that loads a layer before the layer it reads from processes stale or missing data.",
)
def job_order(snap: Snapshot, profile: Profile) -> Iterator[Hit]:
    if (project := _project(snap)) is None:
        return
    for job in project.jobs:
        entries = {e.name: e for e in job.entries}
        loads: list[tuple[str, Layer]] = []
        for name in _visit_order(job):
            entry = entries.get(name)
            unit = project.unit(entry.resolved_path) if entry is not None and entry.enabled and entry.resolved_path else None
            layer = _unit_layer(unit, snap, profile) if unit is not None else None
            if layer is not None:
                loads.append((name, layer))
        for i, (a, la) in enumerate(loads):
            for b, lb in loads[i + 1 :]:
                if lb.name != la.name and lb.name in la.reads_from:
                    yield Hit(
                        "etl_job",
                        f"etl:{job.path}#{a} before {b}",
                        f"{a} ({la.name}) runs before {b} ({lb.name}) that it depends on",
                        "-- reorder the job so the source layer loads first",
                    )


@rule(
    "ETL_MULTIPLE_WRITERS",
    Category.ETL,
    Severity.MEDIUM,
    "A table loaded by several ETL files has no single owner; loads overwrite or duplicate each other.",
)
def multiple_writers(snap: Snapshot, profile: Profile) -> Iterator[Hit]:
    if (project := _project(snap)) is None:
        return
    writers: dict[str, tuple[str, set[str]]] = {}
    for unit in project.units:
        for write in unit.writes:
            if _is_variable(write.table):
                continue
            writers.setdefault(write.table.lower(), (write.table, set()))[1].add(unit.path)
    for table, paths in writers.values():
        if len(paths) > 1:
            yield Hit("etl_table", f"etl:table {table}", f"written by {len(paths)} ETL units: {', '.join(sorted(paths))}", None)


def _skip_write(table: str, collected: set[str], ignored: set[str]) -> bool:
    """True when the database cannot vouch for this write: variable name, or schema not collected/ignored."""
    if _is_variable(table):
        return True
    if "." in table:
        schema = table.split(".", 1)[0].strip('"').lower()
        return schema not in collected or schema in ignored
    return False


@rule(
    "ETL_TARGET_MISSING",
    Category.ETL,
    Severity.HIGH,
    "An ETL write to a table that is not in the database fails at run time or loads the wrong place.",
)
def target_missing(snap: Snapshot, profile: Profile) -> Iterator[Hit]:
    if (project := _project(snap)) is None or not snap.tables:
        return
    collected = {t.schema.lower() for t in snap.tables}
    ignored = {s.lower() for s in profile.ignore_schemas}
    for unit in project.units:
        for write in unit.writes:
            if _skip_write(write.table, collected, ignored):
                continue
            if "." not in write.table and sum(t.name.lower() == write.table.lower() for t in snap.tables) > 1:
                continue  # ambiguous unqualified name: cannot tell
            if _find_table(snap, write.table) is None:
                yield Hit("etl_write", _obj(unit.path, write.origin), f"writes {write.table}, which does not exist in the database", None)


@rule(
    "ETL_UNLOADED_TABLE",
    Category.ETL,
    Severity.LOW,
    "A table in a layer that must be loaded, but that no ETL file or routine writes, stays empty or stale.",
)
def unloaded_table(snap: Snapshot, profile: Profile) -> Iterator[Hit]:
    if (project := _project(snap)) is None or not snap.tables:
        return
    written = {w.table.lower() for u in project.units for w in u.writes if not _is_variable(w.table)}
    written.update(d.lower() for u in project.units for d in u.defines)
    for q in snap.queries:
        if q.kind == "function":
            written.update(t.lower() for t in written_tables(q.sql))
    for t in snap.tables:
        if t.kind != "table":
            continue
        layer = layer_of(t.schema, t.name, profile.layers)
        if layer is None or not layer.reads_from:
            continue
        if t.fqn.lower() in written or t.name.lower() in written:
            continue
        yield Hit("table", t.fqn, "no ETL or database routine loads this table", None)


@rule(
    "ETL_TARGET_REQUIRED_COLUMN",
    Category.ETL,
    Severity.MEDIUM,
    "Target tables must carry the audit columns the profile requires (e.g. load timestamp).",
)
def target_required_column(snap: Snapshot, profile: Profile) -> Iterator[Hit]:
    if (project := _project(snap)) is None or not snap.tables:
        return
    required = profile.etl.required_target_columns
    seen: set[tuple[str, str]] = set()
    collected = {t.schema.lower() for t in snap.tables}
    ignored = {s.lower() for s in profile.ignore_schemas}
    for unit in project.units:
        for write in unit.writes:
            if _skip_write(write.table, collected, ignored):
                continue
            found = _find_table(snap, write.table)
            if found is None:
                continue
            have = {c.name.lower() for c in found.columns}
            for column in required:
                if column.lower() not in have and (found.fqn, column) not in seen:
                    seen.add((found.fqn, column))
                    yield Hit("etl_table", f"etl:table {found.fqn}.{column}", f"missing required column {column}", None)
