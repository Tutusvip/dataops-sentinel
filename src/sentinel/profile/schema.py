"""Pydantic models for sentinel.yaml. Extra keys are rejected so typos surface immediately."""

from __future__ import annotations

import re
from datetime import date
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from sentinel.models import Severity


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)


class ConnectionConfig(_Strict):
    dsn_env: str = "SENTINEL_DSN"


class NamingConfig(_Strict):
    table_plurality: Literal["consistent", "singular", "plural"] = "consistent"
    forbidden_prefixes: list[str] = []
    pk_column: str = "id"  # NAM_PK_NAME expected name; '{table}' = normalized table name (e.g. id_{table})
    boolean_prefixes: list[str] = []
    timestamp_suffixes: list[str] = []
    date_suffixes: list[str] = []
    timestamp_prefixes: list[str] = []
    date_prefixes: list[str] = []
    money_column_patterns: list[str] = []


class Layer(_Strict):
    name: str = Field(pattern=r"^[a-z][a-z0-9_]*$")
    db_schema: str | None = Field(default=None, alias="schema")
    prefix: list[str] = []
    reads_from: list[str] = []

    @field_validator("prefix", mode="before")
    @classmethod
    def _prefix_as_list(cls, value: object) -> object:
        if value is None:
            return []
        if isinstance(value, str):
            return [value] if value else []
        if isinstance(value, list):
            return [p for p in value if p]
        return value

    @model_validator(mode="after")
    def _needs_anchor(self) -> Layer:
        if self.db_schema is None and not self.prefix:
            raise ValueError(f"layer '{self.name}' needs a schema or a prefix")
        return self


class RuleConfig(_Strict):
    enabled: bool = True
    severity: Severity | None = None


class ExceptionEntry(_Strict):
    rule: str  # rule id or "*"
    object: str  # fqn or glob, e.g. "legacy.*"
    reason: str = Field(min_length=3)
    expires: date | None = None


class AppliesTo(_Strict):
    layer: str | None = None
    db_schema: str | None = Field(default=None, alias="schema")
    object_type: Literal["table", "view", "any"] = "table"
    name_glob: str | None = None


class CustomRule(_Strict):
    id: str = Field(pattern=r"^[A-Z][A-Z0-9_]+$")
    description: str = Field(min_length=3, max_length=300)
    severity: Severity = Severity.MEDIUM
    applies_to: AppliesTo = AppliesTo()
    require_columns: list[str] = []
    forbid_columns: list[str] = []
    name_pattern: str | None = None
    require_comment: bool = False

    @field_validator("name_pattern")
    @classmethod
    def _valid_regex(cls, value: str | None) -> str | None:
        if value is not None:
            try:
                re.compile(value)
            except re.error as exc:
                raise ValueError(f"invalid regex {value!r}: {exc}") from exc
        return value

    @model_validator(mode="after")
    def _has_a_check(self) -> CustomRule:
        if not (self.require_columns or self.forbid_columns or self.name_pattern or self.require_comment):
            raise ValueError(
                f"custom rule '{self.id}' needs at least one check "
                "(require_columns, forbid_columns, name_pattern, require_comment)"
            )
        return self


class Budgets(_Strict):
    max_response_tokens: int = Field(default=4000, ge=500, le=25000)
    default_page_size: int = Field(default=20, ge=1, le=100)
    max_page_size: int = Field(default=100, ge=1, le=500)
    max_tool_calls_per_session: int = Field(default=200, ge=1)
    db_statement_timeout_ms: int = Field(default=5000, ge=100)


class QueriesConfig(_Strict):
    workload_top_n: int = Field(default=50, ge=0, le=1000)
    large_offset: int = Field(default=1000, ge=1)
    top_cost_report: int = Field(default=10, ge=0, le=100)
    allow_truncate_reload: bool = False


class OperationsConfig(_Strict):
    dead_tuple_ratio: float = Field(default=0.2, gt=0, le=1)
    min_dead_tuples: int = Field(default=1000, ge=0)
    stale_stats_mod_ratio: float = Field(default=0.2, gt=0)


class DataConfig(_Strict):
    enabled: bool = False
    sample_rows: int = Field(default=1000, ge=10, le=100000)
    tables: list[str] = []
    natural_keys: dict[str, list[str]] = {}
    domains: dict[str, list[str]] = {}
    sensitive_columns: list[str] = []
    min_rows_not_null: int = Field(default=100, ge=1)


class JiraConfig(_Strict):
    url: str = ""
    project_key: str = ""
    issue_type: str = "Task"
    email_env: str = "JIRA_EMAIL"
    token_env: str = "JIRA_API_TOKEN"


class GitHubConfig(_Strict):
    repo: str = ""
    token_env: str = "GITHUB_TOKEN"
    api_url: str = "https://api.github.com"

    @field_validator("api_url")
    @classmethod
    def _https_only(cls, value: str) -> str:
        if not value.startswith("https://"):
            raise ValueError("github.api_url must start with https://")
        return value


class IssuesConfig(_Strict):
    provider: Literal["none", "jira", "github"] = "none"
    min_severity: Severity = Severity.HIGH
    min_runs: int = Field(default=2, ge=1)
    window_runs: int = Field(default=5, ge=1, le=100)
    max_objects: int = Field(default=50, ge=1, le=200)
    jira: JiraConfig = JiraConfig()
    github: GitHubConfig = GitHubConfig()

    @model_validator(mode="after")
    def _provider_settings(self) -> IssuesConfig:
        if self.min_runs > self.window_runs:
            raise ValueError("issues.min_runs must be <= issues.window_runs")
        if self.provider == "jira":
            if not self.jira.url.startswith("https://") or not self.jira.project_key:
                raise ValueError("issues.provider 'jira' needs jira.url (https://...) and jira.project_key")
        elif self.provider == "github" and not re.fullmatch(r"[\w.-]+/[\w.-]+", self.github.repo):
            raise ValueError("issues.provider 'github' needs github.repo in the form owner/name")
        return self


def _check_regex(pattern: str) -> None:
    try:
        re.compile(pattern)
    except re.error as exc:
        raise ValueError(f"invalid regex {pattern!r}: {exc}") from exc


class EtlConfig(_Strict):
    root: str = ""
    exclude: list[str] = []
    folder_layers: dict[str, str] = {}
    obsolete_dir_patterns: list[str] = ["obsolet", "backup", "bkp", "_old", "deprecated", "antigo"]
    generic_step_patterns: list[str] = []
    file_name_pattern: str = ""
    min_commit_size: int = Field(default=1000, ge=1)
    full_reload_max_rows: int = Field(default=1_000_000, ge=1)
    required_target_columns: list[str] = []
    archive_dir: str = ""  # reserved for ETL C/D
    dbt_target_schema: str = ""  # dbt target.schema; unknown unless set

    @field_validator("generic_step_patterns")
    @classmethod
    def _valid_step_patterns(cls, value: list[str]) -> list[str]:
        for pattern in value:
            _check_regex(pattern)
        return value

    @field_validator("file_name_pattern")
    @classmethod
    def _valid_file_pattern(cls, value: str) -> str:
        if value:
            _check_regex(value)
        return value


# Column type families accepted in conventions.concepts[*].types. A column belongs to a family through its
# pg_type name (udt_name) or its format_type() text (data_type); both are looked up in the maps below.
TYPE_FAMILIES = frozenset(
    {"date", "timestamp", "timestamptz", "numeric", "integer", "bigint", "smallint", "text", "varchar", "double"}
)
_TYPE_ALIASES = {
    "int2": "smallint",
    "int4": "integer",
    "int": "integer",
    "int8": "bigint",
    "float4": "double",
    "float8": "double",
    "real": "double",
    "double precision": "double",
    "decimal": "numeric",
    "bpchar": "varchar",
    "character": "varchar",
    "character varying": "varchar",
    "timestamp without time zone": "timestamp",
    "timestamp with time zone": "timestamptz",
}


def type_family(udt_name: str, data_type: str = "") -> str | None:
    """Family of a column type (udt_name first, then data_type without a length), or None if unmapped."""
    for raw in (udt_name, re.sub(r"\(.*\)", "", data_type)):
        key = raw.strip().lower()
        if key in TYPE_FAMILIES:
            return key
        if key in _TYPE_ALIASES:
            return _TYPE_ALIASES[key]
    return None


class Concept(_Strict):
    prefix: str = ""
    alternatives: list[str] = []
    types: list[str] = []
    detect_by_type: bool = False  # flag columns of `types` that lack the prefix

    @field_validator("types")
    @classmethod
    def _known_types(cls, value: list[str]) -> list[str]:
        families = []
        for item in value:
            family = type_family(item)
            if family is None:
                raise ValueError(
                    f"unknown type family {item!r}; use one of: {', '.join(sorted(TYPE_FAMILIES))}"
                )
            families.append(family)
        return families


class ConventionsConfig(_Strict):
    applies_to_layers: list[str] = []
    view_prefix: str = ""
    word_separator: str = "_"
    concepts: dict[str, Concept] = {}
    redundant_words: dict[str, list[str]] = {}
    vocabulary: list[str] = []  # extra words for the word-separation check

    @model_validator(mode="after")
    def _consistent(self) -> ConventionsConfig:
        sep = self.word_separator
        if not sep:
            raise ValueError("conventions.word_separator cannot be empty")
        if self.view_prefix and not self.view_prefix.endswith(sep):
            raise ValueError(f"conventions.view_prefix {self.view_prefix!r} must end with {sep!r}")
        seen: dict[str, str] = {}
        for name, concept in self.concepts.items():
            if not concept.prefix:
                continue
            if not concept.prefix.endswith(sep):
                raise ValueError(f"conventions.concepts.{name}.prefix {concept.prefix!r} must end with {sep!r}")
            if concept.prefix in seen:
                raise ValueError(
                    f"conventions.concepts: concepts {seen[concept.prefix]!r} and {name!r} "
                    f"share the prefix {concept.prefix!r}; concept names and prefixes must be unique"
                )
            seen[concept.prefix] = name
        for name, concept in self.concepts.items():
            for alt in concept.alternatives:
                if not alt:
                    raise ValueError(f"conventions.concepts.{name}.alternatives cannot contain an empty string")
                if not alt.endswith(sep):
                    raise ValueError(f"conventions.concepts.{name}.alternatives {alt!r} must end with {sep!r}")
                if alt in seen:
                    raise ValueError(
                        f"conventions.concepts.{name}.alternatives {alt!r} is the prefix of concept {seen[alt]!r}; "
                        "remove it from the alternatives"
                    )
        by_type: dict[str, str] = {}
        for name, concept in self.concepts.items():
            if not (concept.detect_by_type and concept.prefix):
                continue
            for family in concept.types:
                if family in by_type:
                    raise ValueError(
                        f"conventions.concepts: {by_type[family]!r} and {name!r} both set detect_by_type on type "
                        f"{family!r}; keep it on one concept or use disjoint types"
                    )
                by_type[family] = name
        for prefix in self.redundant_words:
            if not prefix.endswith(sep):
                raise ValueError(f"conventions.redundant_words key {prefix!r} must end with {sep!r}")
        return self


_QUALIFIED = re.compile(r"^[^.\s]+\.[^.\s]+$")


class Relationship(_Strict):
    """A documented (logical) foreign key, for warehouses whose loads (TRUNCATE) cannot keep real FKs."""

    child: str
    columns: list[str] = Field(min_length=1)
    parent: str
    parent_columns: list[str] = []  # default: same names as columns
    name: str = ""

    @model_validator(mode="after")
    def _consistent(self) -> Relationship:
        for label, value in (("child", self.child), ("parent", self.parent)):
            if not _QUALIFIED.match(value):
                raise ValueError(f"relationship {label} {value!r} must be a qualified name like schema.table")
        if not self.parent_columns:
            self.parent_columns = list(self.columns)
        if len(self.parent_columns) != len(self.columns):
            raise ValueError(
                f"relationship {self.child}->{self.parent}: columns and parent_columns must have the same count"
            )
        return self

    @property
    def label(self) -> str:
        return f"rel:{self.child}->{self.parent}"


class SourceConfig(_Strict):
    name: str = Field(min_length=1)
    connections: list[str] = []
    tables: list[str] = []


class Profile(_Strict):
    extends: Literal["default"] = "default"
    connection: ConnectionConfig = ConnectionConfig()
    naming: NamingConfig = NamingConfig()
    layers: list[Layer] = []
    rules: dict[str, RuleConfig] = {}
    exceptions: list[ExceptionEntry] = []
    custom_rules: list[CustomRule] = []
    ignore_schemas: list[str] = []
    plugins: list[Annotated[str, Field(pattern=r"^[A-Za-z_][A-Za-z0-9_.]*$")]] = []
    budgets: Budgets = Budgets()
    queries: QueriesConfig = QueriesConfig()
    operations: OperationsConfig = OperationsConfig()
    data: DataConfig = DataConfig()
    issues: IssuesConfig = IssuesConfig()
    etl: EtlConfig = EtlConfig()
    conventions: ConventionsConfig = ConventionsConfig()
    sources: list[SourceConfig] = []
    relationships: list[Relationship] = []
    store_path: str = "~/.sentinel/sentinel.db"
    report_dir: str = "sentinel-reports"

    @model_validator(mode="after")
    def _layer_references(self) -> Profile:
        names = [layer.name for layer in self.layers]
        duplicated = sorted({n for n in names if names.count(n) > 1})
        if duplicated:
            raise ValueError(f"duplicated layer names: {', '.join(duplicated)}")
        for layer in self.layers:
            for target in layer.reads_from:
                if target not in names:
                    raise ValueError(f"layer '{layer.name}' reads from unknown layer '{target}'")
        for layer_name in self.conventions.applies_to_layers:
            if layer_name not in names:
                raise ValueError(
                    f"conventions.applies_to_layers: unknown layer '{layer_name}'; use one of: {', '.join(names) or '-'}"
                )
        source_names = [src.name for src in self.sources]
        dup_sources = sorted({n for n in source_names if source_names.count(n) > 1})
        if dup_sources:
            raise ValueError(f"duplicated source names: {', '.join(dup_sources)}")
        for custom in self.custom_rules:
            if custom.applies_to.layer and custom.applies_to.layer not in names:
                raise ValueError(f"custom rule '{custom.id}' applies to unknown layer '{custom.applies_to.layer}'")
        return self

    def layer(self, name: str) -> Layer | None:
        return next((layer for layer in self.layers if layer.name == name), None)
