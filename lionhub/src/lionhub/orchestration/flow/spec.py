"""Shared parsing and static validation for flow and playbook specs."""

from __future__ import annotations

import json
import logging
import math
from pathlib import Path
from typing import Any, NamedTuple

from lionagi.service.providers import EFFORT_LEVELS
from lionhub.orchestration.spec_limits import MAX_SPEC_PROMPT_CHARS

FLOW_SPEC_FIELDS = frozenset(
    {
        "agent",
        "argument-hint",
        "args",
        "strict_args",
        "artifacts",
        "bare",
        "description",
        "dry_run",
        "effort",
        "github_pr",
        "max_agents",
        "max_ops",
        "model",
        "name",
        "pack",
        "prompt",
        "reactive",
        "save",
        "show_graph",
        "team_attach",
        "team_mode",
        "with_synthesis",
        "workers",
    }
    | {"bypass", "links", "permission_mode", "steps", "use", "yolo"}
)

#: Keys of the ``github-pr`` field: the pull request (a number, URL or branch), its repository
#: in ``[HOST/]OWNER/REPO`` form, and the style the launcher posts the run's report in. Each value
#: is a string and may name the playbook's arguments as ``{name}`` placeholders, filled at launch.
GITHUB_PR_KEYS = frozenset({"pr", "repo", "comment"})

#: How the launcher posts a ``github-pr`` run's report; ``none`` posts nothing.
GITHUB_PR_COMMENT_STYLES: tuple[str, ...] = ("none", "brief", "substantive", "full")

_PRESERVE_DASHED = frozenset({"argument-hint"})


# The dot cannot collide with a playbook's own flag. This option is consumed
# at CLI entry, outside the parser used to publish help and MCP schemas.
_PLAYBOOK_ARGS = "--playbook.args"
_MAX_PLAYBOOK_ARG_BYTES = 64 * 1024


def _playbook_arg_map(pairs):
    result = {}
    for key, value in pairs:
        if not isinstance(key, str):
            raise ValueError("Invalid playbook argument name")
        name = key.replace("-", "_")
        if name in result or not name.replace("_", "").isalnum():
            raise ValueError("Duplicate or invalid playbook argument name")
        if not isinstance(value, str | int | float | bool) or (
            isinstance(value, float) and not math.isfinite(value)
        ):
            raise ValueError("Playbook arguments must be finite scalars")
        if isinstance(value, str):
            if "\0" in value:
                raise ValueError("Invalid playbook argument")
            value.encode()
        result[name] = value
    return result


def _check_playbook_arg_size(raw: str) -> None:
    if len(raw) > _MAX_PLAYBOOK_ARG_BYTES or len(raw.encode()) > _MAX_PLAYBOOK_ARG_BYTES:
        raise ValueError("Playbook arguments exceed 64 KiB")


def _forward_playbook_args(values: dict) -> str:
    payload = _playbook_arg_map(values.items())
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    _check_playbook_arg_size(raw)
    return f"{_PLAYBOOK_ARGS}={raw}"


def _take_playbook_args(argv: list[str]) -> dict | None:
    """Consume a single option from the private copy of the flow command line."""
    values = None
    for i, arg in enumerate(argv):
        if arg == "--":
            break
        option, _, raw = arg.partition("=")
        if option != _PLAYBOOK_ARGS:
            continue
        if values is not None:
            raise ValueError("Repeated playbook argument map")
        _check_playbook_arg_size(raw)
        try:
            values = json.loads(raw, object_pairs_hook=_playbook_arg_map)
        except (ValueError, RecursionError):
            raise ValueError("Invalid playbook argument map") from None
        if not isinstance(values, dict):
            raise ValueError("Expected a playbook argument map")
        index = i
    if values is not None:
        del argv[index]
    return values


def _parse_argument_hint(hint: str) -> dict:
    """Parse CC-style argument-hint string into an args schema."""
    import re

    schema: dict = {}
    pattern = re.compile(r"\[--([a-zA-Z][a-zA-Z0-9_-]*)(?:\s+([A-Z_][A-Z0-9_]*))?\]")
    for match in pattern.finditer(hint or ""):
        flag_name = match.group(1).replace("-", "_")
        value_placeholder = match.group(2)
        if value_placeholder is None:
            schema[flag_name] = {"type": "bool", "default": False}
        else:
            schema[flag_name] = {"type": "str", "default": None}
    return schema


def _coerce_arg_value(name: str, value, type_str: str):
    if value is None:
        return None, None
    if type_str == "bool":
        return bool(value), None
    if type_str == "str":
        return str(value), None
    try:
        if type_str == "int":
            return int(value), None
        if type_str == "float":
            return float(value), None
    except (TypeError, ValueError):
        return (
            None,
            f"arg --{name.replace('_', '-')} expected {type_str}, got {value!r}",
        )
    return value, None


def _derive_args_schema_from_spec(spec: dict) -> dict:
    if isinstance(spec.get("args"), dict):
        schema: dict = {}
        for name, field in spec["args"].items():
            if not isinstance(field, dict):
                continue
            schema[name] = {
                "type": field.get("type", "str"),
                "default": field.get("default"),
                "help": field.get("help", ""),
            }
        return schema
    if spec.get("argument-hint"):
        return _parse_argument_hint(spec["argument-hint"])
    return {}


def _playbook_values(schema: dict, supplied: dict, *, forwarded: bool) -> dict:
    """Apply defaults and coerce supplied values using the declared types."""
    values = {}
    for name, field in schema.items():
        if field.get("default") is not None:
            values[name] = field["default"]
        raw = supplied.get(name)
        if raw is None:
            continue
        kind = field.get("type", "str")
        if forwarded:
            if kind == "bool":
                if str(raw).lower() not in ("true", "false"):
                    raise ValueError(f"Expected boolean playbook argument {name!r}")
                raw = str(raw).lower() == "true"
            elif isinstance(raw, bool):
                raise ValueError(f"Unexpected boolean playbook argument {name!r}")
            else:
                raw = str(raw)
        value, err = _coerce_arg_value(name, raw, kind)
        if forwarded and (err or isinstance(value, float) and not math.isfinite(value)):
            raise ValueError(f"Invalid playbook argument {name!r}")
        if err:
            raise ValueError(err)
        values[name] = value
    return values


def normalize_flow_spec_keys(data: dict[Any, Any]) -> dict[str, Any]:
    """Normalize dashed top-level keys exactly as the CLI loader does."""
    normalized: dict[str, Any] = {}
    for key, value in data.items():
        if not isinstance(key, str):
            raise ValueError(f"spec keys must be strings, got {type(key).__name__}")
        if key in _PRESERVE_DASHED or "-" not in key:
            normalized[key] = value
        else:
            normalized[key.replace("-", "_")] = value
    return normalized


def flow_spec_yaml_key(key: str) -> str:
    """Return the preferred YAML spelling for one canonical spec field."""
    if key in _PRESERVE_DASHED:
        return key
    return key.replace("_", "-")


def load_flow_spec(path: str | Path) -> dict[str, Any]:
    """Load and normalize one YAML or JSON flow spec."""
    return _read_flow_spec(Path(path).expanduser())


class _ApprovedPlaybook(NamedTuple):
    qualified_name: str
    path: Path
    spec: dict


def _read_flow_spec(spec_path: Path, version: str | None = None) -> dict[str, Any]:
    if not spec_path.is_file():
        raise ValueError(f"spec file not found: {spec_path}")
    try:
        if version is None:
            text = spec_path.read_text()
        else:
            from hashlib import sha256

            raw = spec_path.read_bytes()
            if version != f"sha256:{sha256(raw).hexdigest()}":
                raise ValueError("Playbook version changed")
            text = raw.decode("utf-8")
        suffix = spec_path.suffix.lower()
        if suffix in (".yaml", ".yml"):
            import yaml

            data = yaml.safe_load(text) or {}
        elif suffix == ".json":
            data = json.loads(text)
        else:
            import yaml

            try:
                data = yaml.safe_load(text) or {}
            except Exception:
                data = json.loads(text)
    except Exception as exc:
        raise ValueError(f"failed to parse spec file {spec_path}: {exc}") from exc

    if not isinstance(data, dict):
        raise ValueError("spec file must contain a YAML/JSON object")
    return normalize_flow_spec_keys(data)


def validate_flow_args_schema(args_schema: Any) -> str | None:
    """Validate a playbook's declared argument schema."""
    if not isinstance(args_schema, dict):
        return f"spec field 'args' must be a dict, got {type(args_schema).__name__}"
    valid_types = {"str", "int", "float", "bool"}
    for name, spec in args_schema.items():
        if not isinstance(name, str) or not name.replace("_", "").isalnum():
            return f"args key {name!r} must be an alphanumeric identifier"
        if not isinstance(spec, dict):
            return f"args[{name!r}] must be a dict, got {type(spec).__name__}"
        type_str = spec.get("type", "str")
        if type_str not in valid_types:
            return f"args[{name!r}].type must be one of {sorted(valid_types)}, got {type_str!r}"
    return None


def _validate_github_pr(value: Any) -> str | None:
    """Check the ``github-pr`` field's shape; placeholders are filled and checked at launch."""
    if not isinstance(value, dict):
        return f"spec field 'github_pr' must be a dict, got {type(value).__name__}"
    for key, item in value.items():
        if key not in GITHUB_PR_KEYS:
            accepted = ", ".join(sorted(GITHUB_PR_KEYS))
            return f"spec field 'github_pr' has unknown key {key!r}; accepted keys: {accepted}"
        if not isinstance(item, str):
            return f"spec field 'github_pr.{key}' must be a string, got {type(item).__name__}"
    if not value.get("pr"):
        return "spec field 'github_pr' must name the pull request in 'pr', for example '{input}'"
    comment = value.get("comment")
    if comment is not None and "{" not in comment and comment not in GITHUB_PR_COMMENT_STYLES:
        return (
            f"spec field 'github_pr.comment' must be one of {list(GITHUB_PR_COMMENT_STYLES)} "
            f"or a placeholder such as '{{comment}}', got {comment!r}"
        )
    return None


def validate_flow_spec_fields(spec: dict[str, Any]) -> str | None:
    """Validate the top-level fields shared by every flow-spec surface."""
    for key in spec:
        if key not in FLOW_SPEC_FIELDS:
            accepted = ", ".join(sorted(FLOW_SPEC_FIELDS))
            return f"unknown spec field {key!r}; accepted fields: {accepted}"

    if "workers" in spec:
        workers = spec["workers"]
        if not isinstance(workers, int) or isinstance(workers, bool):
            return f"spec field 'workers' must be an integer, got {type(workers).__name__}"
        if not (1 <= workers <= 32):
            return f"spec field 'workers' must be in [1, 32], got {workers}"

    for key in ("max_ops", "max_agents"):
        if key not in spec:
            continue
        value = spec[key]
        if not isinstance(value, int) or isinstance(value, bool):
            return f"spec field {key!r} must be an integer, got {type(value).__name__}"
        if not (0 <= value <= 50):
            return (
                f"spec field {key!r} must be in [0, 50] "
                f"(0 = no shared ceiling; reactive spawns are capped at 20), got {value}"
            )

    effort = spec.get("effort")
    if effort is not None:
        if not isinstance(effort, str):
            return f"spec field 'effort' must be a string, got {type(effort).__name__}"
        if effort not in EFFORT_LEVELS:
            allowed = sorted(EFFORT_LEVELS)
            return f"spec field 'effort' must be one of {allowed}, got {effort!r}"

    if "with_synthesis" in spec:
        value = spec["with_synthesis"]
        if not isinstance(value, bool | str):
            return (
                f"spec field 'with_synthesis' must be bool or str (model spec), "
                f"got {type(value).__name__}"
            )

    for bool_field in ("bare", "dry_run", "show_graph", "strict_args"):
        if bool_field in spec:
            value = spec[bool_field]
            if not isinstance(value, bool):
                return f"spec field {bool_field!r} must be a bool, got {type(value).__name__}"

    if "prompt" in spec:
        prompt = spec["prompt"]
        if not isinstance(prompt, str):
            return f"spec field 'prompt' must be a string, got {type(prompt).__name__}"
        if len(prompt) > MAX_SPEC_PROMPT_CHARS:
            return (
                f"spec field 'prompt' exceeds maximum length of {MAX_SPEC_PROMPT_CHARS} characters"
            )

    if "save" in spec:
        save = spec["save"]
        if not isinstance(save, str):
            return f"spec field 'save' must be a string, got {type(save).__name__}"

    for str_field in ("model", "agent", "team_mode", "team_attach", "reactive"):
        if str_field in spec:
            value = spec[str_field]
            if not isinstance(value, str):
                return f"spec field {str_field!r} must be a string, got {type(value).__name__}"

    if "github_pr" in spec:
        github_pr_err = _validate_github_pr(spec["github_pr"])
        if github_pr_err is not None:
            return github_pr_err

    if "artifacts" in spec:
        artifacts = spec["artifacts"]
        if artifacts is None:
            return "spec field 'artifacts' must be a dict, got NoneType"
        try:
            from lionhub.state.artifact_verifier import (
                validate_artifact_contract,
                warn_unknown_artifact_keys,
            )

            validate_artifact_contract(artifacts)
            warn_unknown_artifact_keys(
                artifacts,
                source="playbook",
                emit=logging.getLogger("lionagi.cli").warning,
            )
        except Exception as exc:
            return f"spec field 'artifacts' is invalid: {exc}"

    return None


def validate_flow_spec(spec: dict[str, Any]) -> str | None:
    """Run every check decidable from normalized spec content alone."""
    error = validate_flow_spec_fields(spec)
    if error is not None:
        return error
    if "args" in spec:
        return validate_flow_args_schema(spec["args"])
    return None
