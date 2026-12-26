# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""The ``child_env`` block of the user settings file: which variables a CLI child agent inherits.

Only the user settings file is read for it. A repository must not widen what an agent launched in it
receives, so a block in a project file is ignored with one warning. A malformed value raises
``ConfigurationError``, so a mistake in the block never starts a child with more than was meant.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from lionagi._errors import ConfigurationError
from lionagi.ln._proc import _pop_state_store_settings
from lionhub.tools.command_env import _ENV_NAME, withhold_studio_credentials

__all__ = ()

logger = logging.getLogger(__name__)

INHERIT = "inherit"
ALLOW_LIST = "allow-list"

#: Project settings files already warned about, so each is reported once per process.
_warned_project_files: set[str] = set()


@dataclass(frozen=True)
class ChildEnvSettings:
    """The resolved block."""

    mode: str = INHERIT
    passed: frozenset[str] = frozenset()
    """The operator's ``pass`` list: exact names that pass besides the listed ones."""


def _refusal(message: str) -> ConfigurationError:
    from lionagi.settings import user_settings_path

    return ConfigurationError(
        f"child_env: {message} (settings file {user_settings_path(check=False)})."
    )


def resolve_child_env(
    settings: Mapping[str, Any] | None = None, *, declared: Iterable[str] = ()
) -> ChildEnvSettings:
    """Read the block from *settings*, or from the user settings file when it is None.

    *declared* is the secret lookup's names, which ``pass`` cannot admit.

    Raises:
        ConfigurationError: the settings file cannot be read, or the block holds an unknown key,
            an unknown mode, or a ``pass`` entry that is not a variable name or never passes.
    """
    if settings is None:
        from lionagi.settings import load_settings

        warn_project_child_env()
        try:
            settings = load_settings(include_project=False)
        except (OSError, ValueError, yaml.YAMLError) as exc:
            # Only the type and the line: a parse error can quote the file.
            mark = getattr(exc, "problem_mark", None)
            line = f" at line {mark.line + 1}" if mark else ""
            raise _refusal(
                f"cannot read the user settings file ({type(exc).__name__}{line})"
            ) from None
    raw = (settings or {}).get("child_env")
    if raw is None:
        return ChildEnvSettings()
    if not isinstance(raw, Mapping):
        raise _refusal("the block must be a mapping with the keys mode and pass")
    unknown = sorted(str(key) for key in raw if key not in ("mode", "pass"))
    if unknown:
        raise _refusal(f"unknown keys {unknown}; the keys are mode and pass")
    mode = raw.get("mode", INHERIT)
    if mode not in (INHERIT, ALLOW_LIST):
        raise _refusal(f"mode must be {INHERIT} or {ALLOW_LIST}")
    names = raw.get("pass", [])
    if not isinstance(names, list):
        raise _refusal("pass must be a list of variable names")
    secret = {name.upper() for name in declared}
    for index, name in enumerate(names):
        # The entry is not repeated: NAME=value written here by mistake would show the value.
        if not isinstance(name, str) or not _ENV_NAME.fullmatch(name):
            raise _refusal(f"pass entry {index + 1} is not an exact variable name")
        if withhold_studio_credentials({name: ""}):
            raise _refusal(f"pass names {name}, a Studio credential, which no child is handed")
        if _pop_state_store_settings({name: ""}):
            raise _refusal(f"pass names {name}, a state-store setting, which no child is handed")
        if name.upper() in secret:
            raise _refusal(
                f"pass names {name}, which secrets.lookup declares; a declared name passes only as "
                "the login the child uses"
            )
    return ChildEnvSettings(mode, frozenset(names))


def warn_project_child_env(project_dir: str | Path | None = None) -> None:
    """Log one warning per process for a project settings file that carries ``child_env``.

    A project file that cannot be read, or whose directory is not trusted, is left to the settings
    loader to report; this never raises.
    """
    from lionagi._lionagi_dir_trust import UntrustedLionagiDirError
    from lionagi.settings import (
        find_project_settings_file,
        load_project_settings_layer,
        user_settings_path,
    )

    try:
        path = find_project_settings_file(project_dir)
        if path is None or str(path) in _warned_project_files:
            return
        layer = load_project_settings_layer(project_dir)
    except (OSError, ValueError, yaml.YAMLError, UntrustedLionagiDirError):
        return
    if isinstance(layer, dict) and "child_env" in layer:
        _warned_project_files.add(str(path))
        logger.warning(
            "child_env in %s is ignored: only the user settings file (%s) is read for it",
            path,
            user_settings_path(check=False),
        )
