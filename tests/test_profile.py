from pathlib import Path

import pytest

from sentinel.errors import SentinelError
from sentinel.models import Severity
from sentinel.profile.loader import load_profile, profile_from_dict, profile_hash


def test_default_profile_loads_with_dbt_style_layers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    p = load_profile()
    assert [layer.name for layer in p.layers] == ["staging", "intermediate", "marts", "reports"]
    assert p.layer("marts").prefix == ["dim_", "fct_"]
    assert p.budgets.max_response_tokens == 4000
    assert p.connection.dsn_env == "SENTINEL_DSN"


def test_sentinel_yaml_in_cwd_is_picked_up(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "sentinel.yaml").write_text("budgets:\n  default_page_size: 7\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    assert load_profile().budgets.default_page_size == 7


def test_user_yaml_merges_over_default(tmp_path: Path) -> None:
    cfg = tmp_path / "sentinel.yaml"
    cfg.write_text(
        "naming:\n  table_plurality: plural\n"
        "budgets:\n  default_page_size: 10\n"
        "rules:\n  NAM_SNAKE_CASE: {severity: LOW}\n",
        encoding="utf-8",
    )
    p = load_profile(cfg)
    assert p.naming.table_plurality == "plural"
    assert p.naming.forbidden_prefixes  # kept from default
    assert p.budgets.default_page_size == 10
    assert p.budgets.max_response_tokens == 4000
    assert p.rules["NAM_SNAKE_CASE"].severity is Severity.LOW


def test_user_layers_replace_default_layers() -> None:
    p = profile_from_dict(
        {
            "layers": [
                {"name": "raw", "schema": "raw"},
                {"name": "marts", "schema": "marts", "prefix": "fct_", "reads_from": ["raw"]},
            ]
        }
    )
    assert [layer.name for layer in p.layers] == ["raw", "marts"]
    assert p.layer("raw").db_schema == "raw"
    assert p.layer("raw").prefix == []
    assert p.layer("marts").prefix == ["fct_"]


def test_unknown_key_is_rejected_with_its_path() -> None:
    with pytest.raises(SentinelError, match=r"budgets\.max_respons_tokens"):
        profile_from_dict({"budgets": {"max_respons_tokens": 10}})


def test_layer_reading_unknown_layer_is_rejected() -> None:
    with pytest.raises(SentinelError, match="unknown layer 'bronze'"):
        profile_from_dict({"layers": [{"name": "marts", "prefix": "fct_", "reads_from": ["bronze"]}]})


def test_layer_without_schema_or_prefix_is_rejected() -> None:
    with pytest.raises(SentinelError, match="needs a schema or a prefix"):
        profile_from_dict({"layers": [{"name": "x"}]})


def test_invalid_yaml_and_missing_file_give_clear_errors(tmp_path: Path) -> None:
    bad = tmp_path / "s.yaml"
    bad.write_text("rules: [unclosed", encoding="utf-8")
    with pytest.raises(SentinelError, match="Invalid YAML"):
        load_profile(bad)
    with pytest.raises(SentinelError, match="Config file not found"):
        load_profile(tmp_path / "missing.yaml")


def test_custom_rule_needs_a_check_and_valid_regex() -> None:
    with pytest.raises(SentinelError, match="at least one check"):
        profile_from_dict({"custom_rules": [{"id": "ACME_X", "description": "nothing"}]})
    with pytest.raises(SentinelError, match="invalid regex"):
        profile_from_dict({"custom_rules": [{"id": "ACME_X", "description": "bad", "name_pattern": "("}]})


def test_custom_rule_with_unknown_layer_is_rejected() -> None:
    with pytest.raises(SentinelError, match="unknown layer 'gold'"):
        profile_from_dict(
            {"custom_rules": [{"id": "ACME_X", "description": "test", "require_comment": True, "applies_to": {"layer": "gold"}}]}
        )


def test_profile_hash_changes_with_content() -> None:
    assert profile_hash(profile_from_dict({})) != profile_hash(profile_from_dict({"budgets": {"default_page_size": 5}}))


def test_unknown_rule_id_suggests_a_close_match() -> None:
    with pytest.raises(SentinelError, match=r"unknown rule 'NAM_SNAKECASE'.*NAM_SNAKE_CASE"):
        profile_from_dict({"rules": {"NAM_SNAKECASE": {"enabled": False}}})


def test_exception_with_unknown_rule_is_rejected() -> None:
    with pytest.raises(SentinelError, match="unknown rule 'NOPE_RULE' in exceptions"):
        profile_from_dict({"exceptions": [{"rule": "NOPE_RULE", "object": "a.b", "reason": "legacy"}]})


def test_custom_rule_cannot_reuse_a_builtin_id() -> None:
    with pytest.raises(SentinelError, match="clashes with a built-in rule"):
        profile_from_dict({"custom_rules": [{"id": "NAM_SNAKE_CASE", "description": "dup", "require_comment": True}]})


def test_default_profile_disables_orphan_rule() -> None:
    assert profile_from_dict({}).rules["LAY_ORPHAN"].enabled is False


def test_unknown_key_gets_a_did_you_mean_suggestion() -> None:
    with pytest.raises(SentinelError, match="did you mean max_response_tokens"):
        profile_from_dict({"budgets": {"max_respons_tokens": 10}})
    with pytest.raises(SentinelError, match="did you mean report_dir"):
        profile_from_dict({"report_dr": "x"})


def test_phase2_profile_sections_have_safe_defaults() -> None:
    p = profile_from_dict({})
    assert p.data.enabled is False
    assert p.data.sample_rows == 1000
    assert p.queries.workload_top_n == 50
    assert p.queries.large_offset == 1000
    assert p.operations.dead_tuple_ratio == 0.2


def test_phase2_profile_sections_validate() -> None:
    with pytest.raises(SentinelError, match=r"data\.sample_rows"):
        profile_from_dict({"data": {"sample_rows": 1}})
    with pytest.raises(SentinelError, match=r"queries\.workload_topn"):
        profile_from_dict({"queries": {"workload_topn": 5}})


def test_issues_config_validation() -> None:
    assert profile_from_dict({}).issues.provider == "none"
    with pytest.raises(SentinelError, match="jira"):
        profile_from_dict({"issues": {"provider": "jira"}})
    with pytest.raises(SentinelError, match="owner/name"):
        profile_from_dict({"issues": {"provider": "github", "github": {"repo": "nope"}}})
    with pytest.raises(SentinelError, match="min_runs"):
        profile_from_dict({"issues": {"min_runs": 6, "window_runs": 5}})
    ok = profile_from_dict({"issues": {"provider": "github", "github": {"repo": "acme/data"}}})
    assert ok.issues.github.token_env == "GITHUB_TOKEN"


def test_issues_bounds_and_github_url() -> None:
    with pytest.raises(SentinelError, match="window_runs"):
        profile_from_dict({"issues": {"window_runs": 101}})
    with pytest.raises(SentinelError, match="github.api_url"):
        profile_from_dict({"issues": {"provider": "github", "github": {"repo": "a/b", "api_url": "http://x"}}})


def test_etl_config_defaults_and_validation() -> None:
    p = profile_from_dict({})
    assert p.etl.root == "" and p.etl.min_commit_size == 1000
    assert "backup" in p.etl.obsolete_dir_patterns
    with pytest.raises(SentinelError, match="generic_step_patterns"):
        profile_from_dict({"etl": {"generic_step_patterns": ["("]}})
    with pytest.raises(SentinelError, match="file_name_pattern"):
        profile_from_dict({"etl": {"file_name_pattern": "("}})


def test_conventions_and_sources_default_empty() -> None:
    p = profile_from_dict({})
    assert p.conventions.concepts == {} and p.conventions.view_prefix == ""
    assert p.conventions.applies_to_layers == [] and p.conventions.word_separator == "_"
    assert p.sources == []


def test_example_profile_loads_with_approved_standard() -> None:
    from pathlib import Path

    from sentinel.profile.loader import load_profile

    p = load_profile(Path(__file__).parent.parent / "sentinel.example.yaml")
    c = p.conventions
    assert c.applies_to_layers == ["staging", "marts"] and c.view_prefix == "vw_"
    assert {k: v.prefix for k, v in c.concepts.items()}["data"] == "dt_"
    assert sorted(v.prefix for v in c.concepts.values()) == sorted(
        ["dt_", "vl_", "id_", "nm_", "cd_", "nr_", "qt_", "st_", "tp_", "ds_"]
    )
    assert c.redundant_words["dt_"] == ["data", "dat", "date", "dt"]
    assert c.concepts["valor"].types == ["numeric"]
    assert [s.name for s in p.sources] == ["erp", "crm"]


def test_conventions_validation_messages() -> None:
    with pytest.raises(SentinelError, match="view_prefix 'vw' must end with '_'"):
        profile_from_dict({"conventions": {"view_prefix": "vw"}})
    with pytest.raises(SentinelError, match="concepts.data.prefix 'dt' must end with '_'"):
        profile_from_dict({"conventions": {"concepts": {"data": {"prefix": "dt"}}}})
    with pytest.raises(SentinelError, match="redundant_words key 'dt' must end with '_'"):
        profile_from_dict({"conventions": {"redundant_words": {"dt": ["data"]}}})
    with pytest.raises(SentinelError, match="share the prefix 'x_'"):
        profile_from_dict({"conventions": {"concepts": {"a": {"prefix": "x_"}, "b": {"prefix": "x_"}}}})
    with pytest.raises(SentinelError, match="unknown type family 'blob'; use one of: bigint"):
        profile_from_dict({"conventions": {"concepts": {"a": {"prefix": "a_", "types": ["blob"]}}}})
    with pytest.raises(SentinelError, match="duplicated source names: erp"):
        profile_from_dict({"sources": [{"name": "erp"}, {"name": "erp"}]})


def test_type_family_normalisation() -> None:
    from sentinel.profile.schema import type_family

    assert type_family("int8", "bigint") == "bigint"
    assert type_family("float8") == "double"
    assert type_family("timestamp", "timestamp without time zone") == "timestamp"
    assert type_family("timestamptz") == "timestamptz"
    assert type_family("bpchar", "character(3)") == "varchar"
    assert type_family("uuid", "uuid") is None
    p = profile_from_dict({"conventions": {"concepts": {"a": {"prefix": "a_", "types": ["int4", "double precision"]}}}})
    assert p.conventions.concepts["a"].types == ["integer", "double"]


def _conv_error(conventions: dict) -> str:
    from sentinel.profile.loader import profile_from_dict

    data = {"layers": [{"name": "trusted", "schema": "trusted"}], "conventions": conventions}
    try:
        profile_from_dict(data)
    except Exception as exc:  # noqa: BLE001
        return str(exc)
    return ""


def test_conventions_validation() -> None:
    assert "unknown layer 'x'; use one of: trusted" in _conv_error({"applies_to_layers": ["x"]})
    base = {"concepts": {"a": {"prefix": "dt_", "alternatives": ["data_"]}, "b": {"prefix": "vl_"}}}
    assert _conv_error(base) == ""
    assert "empty" in _conv_error({"concepts": {"a": {"prefix": "dt_", "alternatives": [""]}}})
    assert "must end with" in _conv_error({"concepts": {"a": {"prefix": "dt_", "alternatives": ["data"]}}})
    clash = {"a": {"prefix": "dt_", "alternatives": ["vl_"]}, "b": {"prefix": "vl_"}}
    assert "prefix of concept 'b'" in _conv_error({"concepts": clash})
    over = {
        "a": {"prefix": "dt_", "types": ["date", "timestamp"], "detect_by_type": True},
        "b": {"prefix": "dh_", "types": ["timestamp"], "detect_by_type": True},
    }
    assert "detect_by_type" in _conv_error({"concepts": over})


def test_relationships_defaults_and_validation() -> None:
    import pytest
    from factories import make_profile

    p = make_profile({"relationships": [{"child": "dw.fato", "columns": ["id_cli"], "parent": "dw.dim"}]})
    assert p.relationships[0].parent_columns == ["id_cli"]
    assert p.relationships[0].label == "rel:dw.fato->dw.dim"
    for bad in (
        {"child": "fato", "columns": ["a"], "parent": "dw.dim"},
        {"child": "dw.fato", "columns": ["a", "b"], "parent": "dw.dim", "parent_columns": ["a"]},
    ):
        with pytest.raises(Exception):
            make_profile({"relationships": [bad]})
