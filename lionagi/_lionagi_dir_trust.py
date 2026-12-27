# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Trusted project ``.lionagi`` directories for runs the MCP server starts (ADR-0088 Amendment 2).

A project ``.lionagi`` directory supplies agent profiles, playbooks and a settings layer. When
``lionagi_dir_trust.gate`` is ``mcp`` in the user-level settings file, the MCP server checks them at
submit and starts each job with ``LIONAGI_DIR_TRUST_GATE`` in its environment. A process with that
variable takes nothing from a project directory that ``li lionagi-dir trust`` has not recorded: it
refuses, naming the file, and never skips the file to carry on without it.

The record and the setting live in the user settings file, ``settings.yaml`` in ``LIONAGI_HOME``
(``lionagi._settings.user_settings_path``). Only the CLI's trust step writes the record. The
user-level ``~/.lionagi`` is never gated.

The MCP server, ``li`` and the profiles and playbooks they read ship with lionagi 1.x. Here the check
guards the project settings layer, in a program that such a run starts.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import yaml

from lionagi._paths import is_user_lionagi_dir

__all__ = (
    "GATE_ENV_VAR",
    "RECORD_KEY",
    "UntrustedLionagiDirError",
    "check_lionagi_dir",
    "gate_active",
    "is_trusted",
    "trusted_lionagi_dirs",
)

GATE_ENV_VAR = "LIONAGI_DIR_TRUST_GATE"
RECORD_KEY = "trusted_lionagi_dirs"


class UntrustedLionagiDirError(Exception):
    """A gated run reached a file in a project ``.lionagi`` directory that is not trusted.

    Deliberately not a ``ValueError``, ``OSError`` or ``FileNotFoundError``: resolvers fall back on
    those (a missing profile becomes a model spec, an unreadable settings file becomes no
    settings), and this refusal must stop the run rather than be read as one of them.
    """

    def __init__(self, what: str, path: str | Path, lionagi_dir: str | Path) -> None:
        self.what = what
        self.path = Path(os.path.realpath(path))
        self.lionagi_dir = Path(os.path.realpath(lionagi_dir))
        super().__init__(
            f"{what} {self.path} comes from {self.lionagi_dir}, which is not a trusted .lionagi "
            "directory; this run was started through the MCP server with lionagi_dir_trust.gate "
            f"set to mcp. Run `li lionagi-dir trust {self.lionagi_dir.parent}` to trust it, or "
            "start the run from a directory without project files."
        )

    def __reduce__(self) -> tuple[Any, ...]:
        return (type(self), (self.what, self.path, self.lionagi_dir))


def _user_settings_path() -> Path:
    from lionagi._settings import user_settings_path

    return user_settings_path()


def _read_user_settings(path: Path) -> dict[str, Any]:
    try:
        text = path.read_text()
    except FileNotFoundError:
        return {}
    data = yaml.safe_load(text) if text.strip() else {}
    return data if isinstance(data, dict) else {}


def gate_active() -> bool:
    """Whether this process checks project directories.

    The variable alone turns the check on, whatever the setting says; the setting decides only
    whether the MCP server puts the variable on the jobs it starts.
    """
    return GATE_ENV_VAR in os.environ


def trusted_lionagi_dirs() -> tuple[str, ...]:
    """The recorded directories, as written by ``li lionagi-dir trust`` (resolved paths).

    A settings file that cannot be read trusts nothing, so a gated run refuses instead of
    running files nobody can show were trusted.
    """
    try:
        settings = _read_user_settings(_user_settings_path())
    except (OSError, yaml.YAMLError):
        return ()
    record = settings.get(RECORD_KEY)
    if not isinstance(record, list):
        return ()
    return tuple(entry for entry in record if isinstance(entry, str))


def is_trusted(lionagi_dir: str | Path) -> bool:
    """Whether *lionagi_dir* is the user-level directory or is recorded, by its resolved path.

    Each directory answers for itself: a record of a parent's ``.lionagi`` covers no directory
    below it, and the reverse. The recorded entries are compared as written, never resolved
    again, so a recorded path later replaced by a link does not carry its trust to the target.
    """
    if is_user_lionagi_dir(Path(lionagi_dir)):
        return True
    return os.path.realpath(lionagi_dir) in trusted_lionagi_dirs()


def check_lionagi_dir(what: str, path: str | Path, lionagi_dir: str | Path) -> None:
    """Refuse *path* from *lionagi_dir* in a gated process unless the directory is trusted.

    *what* is ``agent profile``, ``playbook`` or ``project settings``. Ungated, this does nothing.
    """
    if not gate_active() or is_trusted(lionagi_dir):
        return
    raise UntrustedLionagiDirError(what, path, lionagi_dir)
