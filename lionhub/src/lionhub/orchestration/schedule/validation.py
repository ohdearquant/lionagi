# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Shared validation for schedule declarations and service requests."""

from __future__ import annotations

import json
import math
import os
import re
from collections.abc import Mapping
from typing import Annotated, Any

from pydantic import WithJsonSchema

from lionagi.ln import parse_duration
from lionhub.orchestration.flow.spec import normalize_flow_spec_keys, validate_flow_spec_fields

# The longest github_filter.result_within accepted: a pull request head left without a result
# for longer than this is not a deadline any reader is waiting on.
RESULT_WITHIN_MAX_SECONDS = 30 * 86400

# The largest run cap, and the longest interval in seconds, a schedule accepts. These columns
# are integer on both backends and PostgreSQL's integer is 32-bit, so a larger value that SQLite
# would store is refused there. 2,147,483,647 seconds is over 68 years.
SCHEDULE_INTEGER_MAX = 2**31 - 1


def is_absolute_result_dir(value: Any) -> bool:
    """Whether *value* can name a ``github_filter.result_dir``: an absolute path, no NUL byte."""
    return isinstance(value, str) and "\x00" not in value and os.path.isabs(value)


def validate_rate_limit(value: Any) -> tuple[int, int] | None:
    """Validate and normalize a schedule rolling-window fire cap.

    ``None`` means unlimited. A configured cap must contain exactly the two
    positive integer fields ``max_fires`` and ``window_sec``. Returning the
    normalized pair keeps service-boundary validation and engine admission on
    one definition of the persisted JSON shape.
    """
    if value is None:
        return None
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (TypeError, ValueError) as exc:
            raise ValueError("rate_limit must be an object") from exc
    if not isinstance(value, Mapping):
        raise ValueError("rate_limit must be an object")
    expected = {"max_fires", "window_sec"}
    if set(value) != expected:
        raise ValueError("rate_limit must contain exactly max_fires and window_sec")
    max_fires = value["max_fires"]
    window_sec = value["window_sec"]
    if isinstance(max_fires, bool) or not isinstance(max_fires, int) or max_fires <= 0:
        raise ValueError("rate_limit.max_fires must be a positive integer")
    if isinstance(window_sec, bool) or not isinstance(window_sec, int) or window_sec <= 0:
        raise ValueError("rate_limit.window_sec must be a positive integer")
    return max_fires, window_sec


# Bounds pages fetched hunting an older, still-undispatched merged PR
# (merged_at can trail the API's updated_at sort key). An incomplete scan
# releases no events and leaves the cursor unchanged; the scheduler reports
# repeated capped polls without dispatch as stalled progress.
_MERGED_MODE_MAX_PAGES = 5


def merged_page_limit(value: object) -> int:
    """Resolve a bounded page limit for a merged pull-request scan."""
    if value is None:
        return _MERGED_MODE_MAX_PAGES
    if type(value) is not int or not 5 <= value <= 100:
        raise ValueError("github_filter.merged_page_limit must be an integer from 5 through 100")
    return value


# CWE-918 defense-in-depth: github_repo must be exactly "owner/name" (one
# slash, no traversal/URL-special chars). The scheduler's GitHub poller and
# the schedule services both call validate_github_repo.
_GITHUB_OWNER_MAX = 39
_GITHUB_REPO_MAX = 100

# Owner: alphanumeric start/end, alphanumeric or hyphen interior.
_GITHUB_OWNER_RE = re.compile(r"^[a-zA-Z0-9]([a-zA-Z0-9-]*[a-zA-Z0-9])?$")
# Repo name: letters/digits/'-'/'_'/'.' only (leading '.' is valid).
_GITHUB_REPO_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")
# Traversal singletons that are structurally valid but semantically forbidden.
_GITHUB_REPO_TRAVERSAL = frozenset({".", ".."})


def validate_github_repo(repo: str) -> None:
    """Raise ValueError if *repo* is not a safe ``owner/name`` pair (CWE-918).

    Defense-in-depth at URL-construction time; the service write boundary
    applies the same check via ``services/schedules._svc_validate_github_repo``.
    """
    if not repo or "/" not in repo:
        raise ValueError(
            f"github_repo {repo!r} is not a valid owner/name identifier. "
            "Expected format: 'owner/repo' with exactly one '/' separator."
        )
    parts = repo.split("/")
    if len(parts) != 2:
        raise ValueError(
            f"github_repo {repo!r} must contain exactly one '/' (got {len(parts) - 1})."
        )
    owner, name = parts

    # --- Owner validation ---
    if not owner:
        raise ValueError(f"github_repo {repo!r}: owner segment is empty.")
    if len(owner) > _GITHUB_OWNER_MAX:
        raise ValueError(
            f"github_repo {repo!r}: owner segment is {len(owner)} chars (max {_GITHUB_OWNER_MAX})."
        )
    if not _GITHUB_OWNER_RE.match(owner):
        raise ValueError(
            f"github_repo {repo!r}: owner {owner!r} is not a valid GitHub owner "
            "identifier (alphanumeric start/end, alphanumeric or '-' interior, "
            "no leading/trailing hyphen)."
        )

    # --- Repo name validation ---
    if not name:
        raise ValueError(f"github_repo {repo!r}: repo name segment is empty.")
    if len(name) > _GITHUB_REPO_MAX:
        raise ValueError(
            f"github_repo {repo!r}: repo name segment is {len(name)} chars "
            f"(max {_GITHUB_REPO_MAX})."
        )
    if not _GITHUB_REPO_NAME_RE.match(name):
        raise ValueError(
            f"github_repo {repo!r}: repo name {name!r} contains characters not "
            "allowed in a GitHub repository name (use letters, digits, '-', '_', '.')."
        )
    if name in _GITHUB_REPO_TRAVERSAL:
        raise ValueError(
            f"github_repo {repo!r}: repo name {name!r} is a path-traversal "
            "singleton and is not a valid repository name."
        )


# The earlier private name, kept for the modules and tests that import it.
_validate_github_repo = validate_github_repo


def is_valid_notify_target(value: object) -> bool:
    """Whether *value* may be a ``github_filter.notify`` target.

    A target is a non-empty string with no control characters that does not start with '-':
    it is substituted into the delivery command's arguments, where a leading '-' would be read
    as an option. The schedule is checked when it is saved and the target again when a notice
    is sent.
    """
    return (
        isinstance(value, str)
        and bool(value.strip())
        and not value.startswith("-")
        and not any(ord(ch) < 32 or ord(ch) == 127 for ch in value)
    )


__all__ = (
    "_GITHUB_OWNER_MAX",
    "_GITHUB_OWNER_RE",
    "_GITHUB_REPO_MAX",
    "_GITHUB_REPO_NAME_RE",
    "_GITHUB_REPO_TRAVERSAL",
    "_GITHUB_FILTER_ALLOWED_EVENTS",
    "_GITHUB_FILTER_ALLOWED_KEYS",
    "_MERGED_MODE_MAX_PAGES",
    "_validate_github_repo",
    "_svc_validate_budget_tokens",
    "_svc_validate_budget_usd",
    "_svc_validate_command_args",
    "_svc_validate_github_filter",
    "_svc_validate_github_repo",
    "_validate_flow_yaml_spec",
    "RESULT_WITHIN_MAX_SECONDS",
    "is_absolute_result_dir",
    "is_valid_notify_target",
    "merged_page_limit",
    "PassEnvField",
    "normalize_pass_env",
    "result_within_seconds",
    "validate_github_repo",
    "validate_rate_limit",
)


def _svc_validate_action_model(model: str | None) -> None:
    """Service-boundary check: reject action_model values that inject CLI flags."""
    if not model:
        return
    from lionhub.orchestration.schedule.action_validation import _validate_action_model

    _validate_action_model(model)


def _svc_validate_identifier(value: str | None, field_name: str) -> None:
    """Service-boundary check: reject identifier fields (agent/project/playbook)
    starting with '-' — a leading '-' would make argparse treat it as a flag."""
    if not value:
        return
    from lionhub.orchestration.schedule.parsing import _validate_identifier

    _validate_identifier(value, field_name)


def _svc_validate_command_args(args: list | None) -> None:
    """Service-boundary check: action_command_args must be a list. Elements are
    ``{{var}}`` templates rendered against trigger_context at fire time, not here."""
    if args is None:
        return
    if not isinstance(args, list):
        raise ValueError(f"action_command_args must be a list of strings, got {args!r}")


PassEnvField = Annotated[
    Any,
    WithJsonSchema({"anyOf": [{"type": "array", "items": {"type": "string"}}, {"type": "null"}]}),
]
"""A request's list of credential names. The model takes any value, because its own type error would
quote what was written; :func:`normalize_pass_env` then refuses what is not a list of names."""


def normalize_pass_env(names: Any, field: str, *, action_kind: Any) -> list[str] | None:
    """The credential names a command action lists, each once, or None when it lists none.

    A refusal names the entry by *field* and position and never quotes it, so a key pasted where
    its name belongs is not printed. A name the launch always removes is refused, because listing
    it would do nothing.
    """
    if names is None or names == []:
        return None
    if not isinstance(names, list):
        raise ValueError(f"{field} must be a list of environment variable names")
    if action_kind != "command":
        raise ValueError(f"{field} applies only to a command action")
    from lionhub.tools.command_env import _ENV_NAME, without_reserved_variables

    kept: dict[str, None] = {}
    for index, name in enumerate(names):
        if not isinstance(name, str) or _ENV_NAME.fullmatch(name) is None:
            raise ValueError(f"{field}[{index}] must be the name of one environment variable")
        if not without_reserved_variables({name: ""}):
            raise ValueError(
                f"{field}[{index}] names a state-store or Studio variable, which a command "
                "never receives"
            )
        kept[name] = None
    return list(kept)


def _svc_validate_budget_usd(budget_usd: Any) -> None:
    """Service-boundary check: reject a non-positive budget_usd. None (unlimited) is always accepted."""
    if budget_usd is None:
        return
    if (
        isinstance(budget_usd, bool)
        or not isinstance(budget_usd, int | float)
        or not math.isfinite(budget_usd)
        or budget_usd <= 0
    ):
        raise ValueError(f"budget_usd must be a finite positive number, got {budget_usd!r}")


def _svc_validate_budget_tokens(budget_tokens: Any) -> None:
    """Service-boundary check: reject a non-positive budget_tokens. None (unlimited) is always accepted."""
    if budget_tokens is None:
        return
    if isinstance(budget_tokens, bool) or not isinstance(budget_tokens, int) or budget_tokens <= 0:
        raise ValueError(f"budget_tokens must be a positive integer, got {budget_tokens!r}")


def _svc_validate_github_repo(repo: str | None) -> None:
    """Service-boundary check: reject github_repo values that would manipulate
    the API path (CWE-918). None is a no-op; an empty string is rejected."""
    if repo is None:
        return
    _validate_github_repo(repo)


# github_filter's known keys. Only "pr_merged" has real dispatch semantics in
# github_poll() today; "pr_opened"/"pr_updated"/"pr_closed" are accepted (the
# frontend ships all four) but currently inert server-side. "once_per_head" fires a
# schedule that is not in merged mode at most once per (PR, head commit). "result_dir" names the
# absolute directory the scheduler keeps each head's result file in; it requires once_per_head.
# "notify" names the target the delivery command is handed once a head's result file is written;
# it requires result_dir. "result_within" is how long a head may go without a completed result
# before the notify target is told; it requires notify.
_GITHUB_FILTER_ALLOWED_KEYS: frozenset[str] = frozenset(
    {
        "state",
        "base",
        "draft",
        "event",
        "same_repo_only",
        "merged_page_limit",
        "once_per_head",
        "result_dir",
        "notify",
        "result_within",
    }
)
_GITHUB_FILTER_ALLOWED_EVENTS: frozenset[str] = frozenset(
    {"pr_merged", "pr_opened", "pr_updated", "pr_closed"}
)


def _svc_validate_github_filter(github_filter: Any) -> None:
    """Service-boundary check: reject unknown github_filter keys/values — a typo'd
    key would otherwise match everything and fire on every poll instead of
    failing loudly at create/update time."""
    if github_filter is None:
        return
    if not isinstance(github_filter, dict):
        raise ValueError(f"github_filter must be an object, got {type(github_filter).__name__!r}")
    unknown = set(github_filter) - _GITHUB_FILTER_ALLOWED_KEYS
    if unknown:
        raise ValueError(
            f"github_filter has unknown key(s) {sorted(unknown)}; allowed keys are "
            f"{sorted(_GITHUB_FILTER_ALLOWED_KEYS)}"
        )
    if "merged_page_limit" in github_filter:
        merged_page_limit(github_filter["merged_page_limit"])
    event = github_filter.get("event")
    if event is not None and event not in _GITHUB_FILTER_ALLOWED_EVENTS:
        raise ValueError(
            f"github_filter.event {event!r} is not a supported value; allowed values "
            f"are {sorted(_GITHUB_FILTER_ALLOWED_EVENTS)} (or omit the key)"
        )
    if "same_repo_only" in github_filter:
        same_repo_only = github_filter["same_repo_only"]
        if not isinstance(same_repo_only, bool):
            raise ValueError(
                "github_filter.same_repo_only must be a boolean, got "
                f"{type(same_repo_only).__name__!r}"
            )
    if "once_per_head" in github_filter:
        once_per_head = github_filter["once_per_head"]
        if not isinstance(once_per_head, bool):
            raise ValueError(
                "github_filter.once_per_head must be a boolean, got "
                f"{type(once_per_head).__name__!r}"
            )
        if once_per_head and event == "pr_merged":
            raise ValueError(
                "github_filter.once_per_head does not apply to event 'pr_merged': "
                "a merged PR already fires once, keyed on its merge"
            )
    if "result_dir" in github_filter:
        result_dir = github_filter["result_dir"]
        if not is_absolute_result_dir(result_dir):
            raise ValueError(
                f"github_filter.result_dir must be an absolute path, got {result_dir!r}"
            )
        if github_filter.get("once_per_head") is not True:
            raise ValueError(
                "github_filter.result_dir requires once_per_head: true; the result file is "
                "kept per pull request head, so the schedule has to run once per head"
            )
    if "notify" in github_filter:
        notify = github_filter["notify"]
        if not is_valid_notify_target(notify):
            # A target starting with '-' would reach the delivery command as an option.
            raise ValueError(
                "github_filter.notify must be a non-empty target with no control "
                f"characters that does not start with '-', got {notify!r}"
            )
        if "result_dir" not in github_filter:
            raise ValueError(
                "github_filter.notify requires result_dir; the notice points at the head's "
                "result file"
            )
    if "result_within" in github_filter:
        result_within_seconds(github_filter["result_within"])
        if "notify" not in github_filter:
            raise ValueError(
                "github_filter.result_within requires notify; the missing-result alert goes "
                "to the notify target"
            )


def result_within_seconds(value: Any) -> float:
    """The seconds a ``github_filter.result_within`` duration names.

    The duration is an integer with a lowercase unit (``s``, ``m``, ``h`` or ``d``), positive
    and at most :data:`RESULT_WITHIN_MAX_SECONDS`. Raises ValueError otherwise.
    """
    try:
        return parse_duration(value, max_seconds=RESULT_WITHIN_MAX_SECONDS)
    except ValueError as exc:
        raise ValueError(
            "github_filter.result_within must be a duration such as '30m', '2h' or '1d', "
            f"at most 30d, got {value!r}"
        ) from exc


def _validate_flow_yaml_spec(yaml_text: str) -> str | None:
    """Parse and validate an inline YAML flow spec; returns an error message on
    failure or None on success. Mirrors _validate_spec_fields() in the CLI —
    that's the authoritative source for field rules."""
    import yaml  # lazy — not needed on every import of this module

    try:
        data = yaml.safe_load(yaml_text)
    except yaml.YAMLError as exc:
        return f"flow_yaml spec is not valid YAML: {exc}"

    if not isinstance(data, dict):
        return f"flow_yaml spec must be a YAML mapping (dict), got {type(data).__name__}"

    for key in data:
        if not isinstance(key, str):
            return f"flow_yaml spec keys must be strings, got {type(key).__name__}"

    return validate_flow_spec_fields(normalize_flow_spec_keys(data))
