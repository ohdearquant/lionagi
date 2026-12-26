# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Name the credentials a command action does not list (ADR-0041 Amendment 21).

A command starts with the daemon's environment, less the variables no command receives. This
module reports what is left of it that holds a credential and that the action's
``action_pass_env`` does not name. It removes nothing and handles names only, never a value.

The names are read before the program starts, so a run that never starts it has them too. They say
what the action does not list, not that a program received it.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Mapping
from typing import Any

from lionagi._errors import ConfigurationError
from lionhub.tools.command_env import unlisted_credential_names, without_reserved_variables
from lionhub.tools.command_env_metadata import configured_command_env_names

__all__ = ("credential_entries",)

_log = logging.getLogger("lionagi.studio.scheduler.command_credentials")

# What the log last said about each action, by its label and its list, so a schedule that fires
# every minute is named once and again only when the names change. An action with
# nothing to say is not kept, and past the limit the one said longest ago is forgotten.
_reported: dict[tuple[str, tuple[str, ...]], object] = {}
_REPORTED_LIMIT = 1024


def _is_new(key: tuple[str, tuple[str, ...]], said: object) -> bool:
    if _reported.get(key) == said:
        return False
    _reported.pop(key, None)
    _reported[key] = said
    if len(_reported) > _REPORTED_LIMIT:
        del _reported[next(iter(_reported))]
    return True


def credential_entries(label: str, action: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The evidence entries for the run record of one command action, usually none or one.

    *action* carries the ``action_*`` fields of a schedule, a queued task or a launch, and *label*
    is how the log names it. Another kind of action has no entry. This never raises, because the
    command runs either way: when the credential names cannot be read, the entry says why.
    """
    if action.get("action_kind") != "command":
        return []
    stored = action.get("action_pass_env")
    listed = tuple(n for n in stored if isinstance(n, str)) if isinstance(stored, list) else ()
    key = (label, listed)
    try:
        names = unlisted_credential_names(
            without_reserved_variables(os.environ),
            declared_names=configured_command_env_names(),
            listed=listed,
        )
    except Exception as exc:  # noqa: BLE001
        # A ConfigurationError is written to name paths only. Another error's text could quote
        # the settings file, which can hold values, so only its type is kept.
        reason = str(exc) if isinstance(exc, ConfigurationError) else type(exc).__name__
        if _is_new(key, reason):
            _log.warning(
                "Which credentials %s does not list could not be checked: %s", label, reason
            )
        return [{"kind": "credentials_unchecked", "reason": reason}]
    if not names:
        _reported.pop(key, None)
        return []
    if _is_new(key, names):
        _log.warning(
            "%s does not list these credentials of the daemon's environment: %s. A command that "
            "starts still receives them. A later release removes them first; the ones named in "
            "passEnv (action_pass_env) stay.",
            label,
            ", ".join(names),
        )
    return [{"kind": "unlisted_credentials", "names": list(names)}]
