# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""What the ``child_env`` allow-list does to a Claude Code launch besides the list itself.

Claude Code applies the ``env`` block of its settings files over the environment it was started
with, and an edit to one during the run. ``CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST`` makes it ignore the
provider choice, address and login variables there (https://code.claude.com/docs/en/env-vars), so the
ones the operator keeps in their own settings are read here and handed to the child instead.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import os
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from lionagi._errors import ConfigurationError
from lionhub.providers._child_environment import (
    _CLAUDE_BACKENDS,
    _CLAUDE_LOGIN_NAMES,
    _CLAUDE_UNCOVERED_CREDENTIALS,
    _CLAUDE_UNCOVERED_SWITCHES,
    LaunchStop,
    Login,
    _is_set,
    select_claude_code_login,
)

__all__ = ()

logger = logging.getLogger(__name__)

MANAGED_BY_HOST = "CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST"
_TELEMETRY = "DISABLE_TELEMETRY"
_ADDRESS = "ANTHROPIC_BASE_URL"
_PASSPHRASE = "CLAUDE_CODE_CLIENT_KEY_PASSPHRASE"  # noqa: S105 - a variable name

#: What decides the route and the certificates of a child's requests, with the value that means
#: "not set" (https://code.claude.com/docs/en/network-config).
_NETWORK_DEFAULTS = {
    **dict.fromkeys(
        (
            "HTTPS_PROXY",
            "https_proxy",
            "HTTP_PROXY",
            "http_proxy",
            "NO_PROXY",
            "no_proxy",
            "NODE_EXTRA_CA_CERTS",
            "NODE_TLS_REJECT_UNAUTHORIZED",
            "CLAUDE_CODE_CLIENT_CERT",
            "CLAUDE_CODE_CLIENT_KEY",
            _PASSPHRASE,
        ),
        "",
    ),
    "CLAUDE_CODE_CERT_STORE": "bundled,system",
}
#: The names the switch makes Claude Code ignore in a settings file.
_PROVIDER_NAMES = _CLAUDE_LOGIN_NAMES.union(
    {_ADDRESS},
    _CLAUDE_BACKENDS,
    _CLAUDE_UNCOVERED_SWITCHES,
    _CLAUDE_UNCOVERED_CREDENTIALS,
    *(backend.names for backend in _CLAUDE_BACKENDS.values()),
    *(group for backend in _CLAUDE_BACKENDS.values() for group in backend.logins),
)
#: Read from the operator's settings into the child's environment, where the list judges them.
_CARRIED_NAMES = _PROVIDER_NAMES | {
    "HTTPS_PROXY",
    "https_proxy",
    "HTTP_PROXY",
    "http_proxy",
    "NO_PROXY",
    "no_proxy",
    "NODE_EXTRA_CA_CERTS",
}
_ALL_SOURCES = frozenset({"user", "project", "local"})


def setting_sources(value: str | None) -> frozenset[str]:
    """The settings files a ``--setting-sources`` value loads; every one without the flag."""
    if value is None:
        return _ALL_SOURCES
    return frozenset(name.strip() for name in value.split(",") if name.strip())


def _env_block(data: Any) -> dict[str, str]:
    block = data.get("env") if isinstance(data, Mapping) else None
    if not isinstance(block, Mapping):
        return {}
    return {
        str(name): value if isinstance(value, str) else json.dumps(value)
        for name, value in block.items()
    }


def _user_settings(env: Mapping[str, str]) -> Any:
    """The user settings file the child itself would load."""
    home = env.get("CLAUDE_CONFIG_DIR") or os.path.join(env.get("HOME") or Path.home(), ".claude")
    path = Path(home) / "settings.json"
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, RecursionError) as exc:
        # Only the type: a parse error can quote the file.
        raise ConfigurationError(
            "child_env mode allow-list cannot tell which login Claude Code would use: "
            f"{path} could not be read ({type(exc).__name__})."
        ) from None


@dataclass
class ClaudeLaunch:
    """One launch: what is known of it before its environment is built, then what ``login`` read."""

    cwd: Path
    chosen: frozenset[str] = frozenset()
    """The names a caller set for this child (``chosen_names``)."""
    account: bool = False
    interactive: bool = False
    sources: frozenset[str] = _ALL_SOURCES
    settings: Any = None
    """The ``--settings`` value, inline JSON or a path read against *cwd*."""
    settings_env: dict[str, str] = field(default_factory=dict, repr=False)
    """The ``env`` blocks of the operator's settings, set by ``login``."""

    def login(self, source: Mapping[str, str]) -> Login:
        """The login this child would use, for the ``child_env`` allow-list."""
        from lionhub.agent._child_env_settings import resolve_child_env

        self.settings_env = _env_block(_user_settings(source)) if "user" in self.sources else {}
        self.settings_env.update(_env_block(self._settings_value()))
        # A value set for this one child stands over a settings file; the launcher's own does not.
        carried = {
            name: value
            for name, value in self.settings_env.items()
            if name in _CARRIED_NAMES and name not in self.chosen
        }
        view = {**source, **carried}
        settled = resolve_child_env().passed | self.chosen
        if _ADDRESS in carried:
            # The stop for an address beside a named account is for the launching environment's.
            settled |= {_ADDRESS}
        login = select_claude_code_login(
            view, account=self.account, interactive=self.interactive, passed=settled
        )
        stops = login.stops
        if self.sources & {"project", "local"} and (why := self._unchecked()):
            stops += (
                LaunchStop(
                    (),
                    f"this launch loads the project's Claude Code settings, and {why}; a launch "
                    "confined by child_sandbox does not load them",
                ),
            )
        added = {MANAGED_BY_HOST: "1"}
        # The switch turns off the opt-out Claude Code applies by itself on a cloud backend.
        if _is_set(view, _TELEMETRY):
            added[_TELEMETRY] = view[_TELEMETRY]
        elif login.selected & {*_CLAUDE_BACKENDS, *_CLAUDE_UNCOVERED_SWITCHES}:
            added[_TELEMETRY] = "1"
        return dataclasses.replace(login, stops=stops, carried=carried, added=added)

    def _unchecked(self) -> str | None:
        """Why nothing shows that a project's settings cannot redirect this launch's requests."""
        from lionhub.providers.anthropic import claude_settings_probe as check
        from lionhub.providers.anthropic.claude_code import resolve_claude_cli

        if self.interactive:
            # It is not handed the settings ``write_settings`` pins, and the check runs ``-p``.
            return "an interactive session has no check that they cannot redirect its requests"
        problem = check.settings_record_problem(resolve_claude_cli())
        return None if problem is None else f"{problem}; `{check.PROBE_COMMAND}` makes the record"

    def _warn_of_project_names(self) -> None:
        """Name what a project's settings file sets and this child ignores, never the value."""
        for source, name in (("project", "settings.json"), ("local", "settings.local.json")):
            path = self.cwd / ".claude" / name
            if source not in self.sources:
                continue
            try:
                block = _env_block(json.loads(path.read_text(encoding="utf-8")))
            except (OSError, ValueError, RecursionError):
                continue
            ignored = sorted(block.keys() & {*_PROVIDER_NAMES, *_NETWORK_DEFAULTS, MANAGED_BY_HOST})
            if ignored:
                logger.warning(
                    "%s sets %s; under the child_env allow-list a Claude Code child ignores that",
                    path,
                    ", ".join(ignored),
                )

    def _settings_value(self) -> dict[str, Any]:
        from lionhub.agent.child_sandbox import _read_settings_value

        return _read_settings_value(self.settings, self.cwd) if self.settings else {}

    def write_settings(self, path: Path, child_env: Mapping[str, str]) -> None:
        """Write the launch's ``--settings`` with the switch and the network names pinned.

        They outrank the project's files, so one of those cannot turn the switch off or choose the
        proxy. A proxy value or the passphrase can be a secret, so only this user can read *path*.
        """
        self._warn_of_project_names()
        pinned = {MANAGED_BY_HOST: "1"}
        for name, unset in _NETWORK_DEFAULTS.items():
            pinned[name] = child_env.get(name, self.settings_env.get(name, "")) or unset
        data = self._settings_value()
        data["env"] = {**_env_block(data), **pinned}
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle)

    def secret_values(self) -> Iterator[str]:
        """The settings' values a log must not echo. Read once ``login`` has run."""
        from lionhub.providers._cli_subprocess import _name_reads_as_credential

        for name, value in self.settings_env.items():
            if value and (name == _PASSPHRASE or _name_reads_as_credential(name)):
                yield value
