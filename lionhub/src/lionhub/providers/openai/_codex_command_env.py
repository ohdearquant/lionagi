# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Keeping a Codex child's login out of the commands it runs (ADR-0041 Amendment 20).

Codex hands a command its whole environment, less the names ``shell_environment_policy.exclude``
matches. A ``-c`` of that key replaces the list a config file sets, so the entry added here carries
the entries already there.
"""

from __future__ import annotations

import tomllib as _tomllib
from collections.abc import Collection, Iterable, Mapping
from pathlib import Path
from typing import Any

from lionagi._errors import ConfigurationError

from ._codex_profile import _read_codex_config, codex_home_for_env
from ._codex_project_layers import _SYSTEM_CONFIG, project_layers

__all__ = ("EXCLUDE_KEY", "command_env_exclusions")

EXCLUDE_KEY = "shell_environment_policy.exclude"


def command_env_exclusions(
    logins: Collection[str],
    overrides: Iterable[Mapping[str, Any]],
    *,
    cwd: Path,
    env: Mapping[str, str],
    user_config: bool = True,
) -> list[str]:
    """The list to set so that no command is handed *logins*; empty when there is none to keep back.

    Every entry of the run's ``-c`` *overrides* and of the system, user and project config files is
    kept, whether or not Codex would have let one file's list replace another's: an entry too many
    hides a variable, and one too few hands it over. *user_config* False is a run that ignores the
    user's file.
    """
    if not logins:
        return []
    found = [_entries(table, "a config override") for table in overrides]
    files = [_SYSTEM_CONFIG]
    if user_config:
        files.append(codex_home_for_env(env) / "config.toml")
    for path in files:
        try:
            found.append(_entries(_read_codex_config(path) or {}, str(path)))
        except ValueError as exc:
            raise ConfigurationError(f"cannot tell what codex hands its commands: {exc}") from None
    for path, text in project_layers(cwd, env):
        try:
            table = _tomllib.loads(text)
        except (_tomllib.TOMLDecodeError, RecursionError):
            if "shell_environment_policy" not in text:
                continue  # it cannot be read, and holds none of these entries
            raise ConfigurationError(
                f"cannot tell what codex hands its commands: {path} cannot be parsed."
            ) from None
        found.append(_entries(table, str(path)))
    return list(
        dict.fromkeys([*(entry for entries in found for entry in entries), *sorted(logins)])
    )


def _entries(table: Mapping[str, Any], where: str) -> list[str]:
    policy = table.get("shell_environment_policy")
    entries = policy.get("exclude", []) if isinstance(policy, Mapping) else []
    if not isinstance(entries, list) or not all(isinstance(entry, str) for entry in entries):
        raise ConfigurationError(f"{EXCLUDE_KEY} in {where} is not a list of names.")
    return entries
