import pytest
from factories import make_profile, snap, table

from sentinel.engine import evaluate
from sentinel.errors import SentinelError


def test_plugin_rules_are_loaded_and_evaluated() -> None:
    p = make_profile({"plugins": ["sentinel_test_plugin"], "rules": {"ACME_NO_TMP_TABLES": {"severity": "HIGH"}}})
    found = {(f.rule_id, f.object_name, f.severity.value) for f in evaluate(snap(table("app.tmp_x")), p).findings}
    assert ("ACME_NO_TMP_TABLES", "app.tmp_x", "HIGH") in found
    make_profile({"plugins": ["sentinel_test_plugin"]})  # importing twice is harmless


def test_missing_plugin_is_instructive() -> None:
    with pytest.raises(SentinelError, match="cannot import plugin 'acme_missing_plugin'"):
        make_profile({"plugins": ["acme_missing_plugin"]})


def test_invalid_plugin_name_is_rejected() -> None:
    with pytest.raises(SentinelError, match="plugins"):
        make_profile({"plugins": ["../evil"]})


def test_plugin_rules_only_run_for_profiles_that_enable_them() -> None:
    make_profile({"plugins": ["sentinel_test_plugin"]})
    found = {f.rule_id for f in evaluate(snap(table("app.tmp_x")), make_profile()).findings}
    assert "ACME_NO_TMP_TABLES" not in found


def test_failed_plugin_import_rolls_back_its_rules(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    import sys

    from sentinel.rules import REGISTRY

    (tmp_path / "acme_half_plugin.py").write_text(
        "from sentinel.models import Category, Severity\n"
        "from sentinel.rules.base import rule\n"
        "@rule('ACME_HALF', Category.CUSTOM, Severity.LOW, 'x')\n"
        "def check(snap, profile):\n    return iter(())\n"
        "raise RuntimeError('boom')\n",
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    for _ in range(2):  # the retry must report the real error, not a duplicate id
        with pytest.raises(SentinelError, match="RuntimeError: boom"):
            make_profile({"plugins": ["acme_half_plugin"]})
        assert "ACME_HALF" not in REGISTRY
    sys.modules.pop("acme_half_plugin", None)


def test_duplicate_rule_error_is_typed(monkeypatch: pytest.MonkeyPatch) -> None:
    import importlib
    import sys

    from sentinel.rules import REGISTRY
    from sentinel.rules.base import DuplicateRuleError

    assert issubclass(DuplicateRuleError, ValueError)
    make_profile({"plugins": ["sentinel_test_plugin"]})
    original = sys.modules["sentinel_test_plugin"]
    monkeypatch.delitem(sys.modules, "sentinel_test_plugin")
    try:
        with pytest.raises(SentinelError, match="duplicate rule id"):
            make_profile({"plugins": ["sentinel_test_plugin"]})
        assert "ACME_NO_TMP_TABLES" in REGISTRY  # a failed duplicate must not unregister the original
    finally:
        sys.modules["sentinel_test_plugin"] = original
    assert importlib.import_module("sentinel_test_plugin") is original


def test_format_profile_counts_builtins_and_lists_plugins() -> None:
    from sentinel.formatting import format_profile
    from sentinel.rules.base import builtin_rules

    p = make_profile({"plugins": ["sentinel_test_plugin"]})
    text = format_profile(p)
    assert f"built-in rules: {len(builtin_rules())}" in text
    assert "plugins: sentinel_test_plugin" in text


def test_plugin_module_matching_is_exact_not_prefix() -> None:
    from sentinel.rules.base import REGISTRY, RuleSpec, active_rules, builtin_rules

    spec = REGISTRY["STR_NO_PK"]

    def fake(module: str) -> RuleSpec:
        def check(snap, profile):
            return iter(())

        check.__module__ = module
        return RuleSpec("X_FAKE", spec.category, spec.severity, "x", check)

    try:
        for module, builtin in (("sentinel.rules_extra", False), ("sentinel.rules.custom", True), ("sentinel.rules", True)):
            REGISTRY["X_FAKE"] = fake(module)
            assert ("X_FAKE" in {s.id for s in builtin_rules()}) is builtin, module
            assert ("X_FAKE" in {s.id for s in active_rules(make_profile())}) is builtin, module
        REGISTRY["X_FAKE"] = fake("acme_rules2.checks")
        assert "X_FAKE" not in {s.id for s in active_rules(make_profile({"plugins": ["sentinel_test_plugin"]}))}
    finally:
        REGISTRY.pop("X_FAKE", None)


def test_format_profile_warns_about_plugins_without_rules(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    import sys

    from sentinel.formatting import format_profile

    (tmp_path / "acme_empty_plugin.py").write_text("X = 1\n", encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    try:
        text = format_profile(make_profile({"plugins": ["sentinel_test_plugin", "acme_empty_plugin"]}))
    finally:
        sys.modules.pop("acme_empty_plugin", None)
    assert "plugins without active rules: acme_empty_plugin" in text
    assert "sentinel_test_plugin" not in text.split("plugins without active rules:")[1]
    assert "without active rules" not in format_profile(make_profile({"plugins": ["sentinel_test_plugin"]}))
