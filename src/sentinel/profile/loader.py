"""Load the built-in profile, merge the client's sentinel.yaml over it and validate."""

from __future__ import annotations

import difflib
import hashlib
import importlib
from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError

from sentinel.errors import SentinelError
from sentinel.profile.schema import Profile

DEFAULT_PROFILE_PATH = Path(__file__).with_name("default.yaml")
DEFAULT_CONFIG_NAME = "sentinel.yaml"


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """Dicts merge recursively; any other value (lists included) replaces the default."""
    merged = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def _read_yaml(path: Path) -> dict[str, Any]:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise SentinelError(f"Invalid YAML in {path}: {exc}") from exc
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise SentinelError(f"{path} must contain a YAML mapping at the top level")
    return data


def _valid_keys(exc: ValidationError, parent_loc: tuple[Any, ...]) -> list[str]:
    """Field names and aliases of the model found at `parent_loc` within the Profile."""
    model: Any = Profile
    for part in parent_loc:
        if isinstance(part, int):
            continue
        field = getattr(model, "model_fields", {}).get(part)
        if field is None:
            for candidate in getattr(model, "model_fields", {}).values():
                if candidate.alias == part:
                    field = candidate
                    break
        if field is None:
            return []
        model = _model_of(field.annotation)
        if model is None:
            return []
    keys: list[str] = []
    for name, field in getattr(model, "model_fields", {}).items():
        keys.append(name)
        if field.alias:
            keys.append(field.alias)
    return keys


def _model_of(annotation: Any) -> Any:
    from pydantic import BaseModel

    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return annotation
    for arg in getattr(annotation, "__args__", ()):
        found = _model_of(arg)
        if found is not None:
            return found
    return None


def _format_errors(exc: ValidationError, source: str) -> str:
    lines = [f"Invalid profile ({source}):"]
    for err in exc.errors():
        location = ".".join(str(part) for part in err["loc"]) or "<root>"
        message = err["msg"]
        if err["type"] == "extra_forbidden" and err["loc"]:
            valid = _valid_keys(exc, err["loc"][:-1])
            close = difflib.get_close_matches(str(err["loc"][-1]), valid, n=1)
            if close:
                message += f" (did you mean {close[0]}?)"
        lines.append(f"  - {location}: {message}")
    return "\n".join(lines)


def load_plugins(names: list[str]) -> None:
    """Import each plugin module so its @rule registrations land in REGISTRY.

    A failed import rolls back the rules it registered, so a retry reports the real error.
    """
    from sentinel.rules import REGISTRY  # local import: rule modules import profile.schema
    from sentinel.rules.base import DuplicateRuleError

    for name in names:
        before = set(REGISTRY)
        try:
            importlib.import_module(name)
        except DuplicateRuleError as exc:
            _rollback(REGISTRY, before)
            raise SentinelError(f"plugin '{name}' registers a duplicate rule id: {_ascii(exc)}") from exc
        except Exception as exc:
            _rollback(REGISTRY, before)
            raise _import_error(name, exc) from exc


def _rollback(registry: dict[str, Any], before: set[str]) -> None:
    for rule_id in set(registry) - before:
        del registry[rule_id]


def _ascii(exc: BaseException) -> str:
    return str(exc).encode("ascii", "replace").decode("ascii")


def _import_error(name: str, exc: Exception) -> SentinelError:
    return SentinelError(
        f"cannot import plugin '{name}' ({type(exc).__name__}: {_ascii(exc)}); "
        "check plugins in sentinel.yaml and that the module is on PYTHONPATH"
    )


def _check_rule_ids(profile: Profile, source: str) -> None:
    from sentinel.rules import REGISTRY  # local import: rule modules import profile.schema

    builtin = set(REGISTRY)
    problems: list[str] = []
    for custom in profile.custom_rules:
        if custom.id in builtin:
            problems.append(f"custom rule '{custom.id}' clashes with a built-in rule id")
    known = sorted(builtin | {c.id for c in profile.custom_rules})

    def unknown(rule_id: str, where: str) -> None:
        close = difflib.get_close_matches(rule_id, known, n=2)
        hint = f" (did you mean {', '.join(close)}?)" if close else ""
        problems.append(f"unknown rule '{rule_id}' in {where}{hint}")

    for rule_id in profile.rules:
        if rule_id not in known:
            unknown(rule_id, "rules")
    for entry in profile.exceptions:
        if entry.rule != "*" and entry.rule not in known:
            unknown(entry.rule, "exceptions")
    if problems:
        raise SentinelError(f"Invalid profile ({source}):\n  - " + "\n  - ".join(problems))


def profile_from_dict(user: dict[str, Any], source: str = "<dict>") -> Profile:
    base = _read_yaml(DEFAULT_PROFILE_PATH)
    try:
        profile = Profile.model_validate(_deep_merge(base, user))
    except ValidationError as exc:
        raise SentinelError(_format_errors(exc, source)) from exc
    load_plugins(profile.plugins)
    _check_rule_ids(profile, source)
    return profile


def load_profile(path: Path | None = None) -> Profile:
    """Load `path`, or ./sentinel.yaml when present, or the built-in default."""
    if path is None:
        candidate = Path.cwd() / DEFAULT_CONFIG_NAME
        if not candidate.exists():
            return profile_from_dict({}, "built-in default")
        path = candidate
    if not path.exists():
        raise SentinelError(f"Config file not found: {path}")
    return profile_from_dict(_read_yaml(path), str(path))


def profile_hash(profile: Profile) -> str:
    return hashlib.sha256(profile.model_dump_json().encode()).hexdigest()[:16]
