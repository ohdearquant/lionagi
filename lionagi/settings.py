# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Where the user's settings file is: which plugins are on, and which the user trusts."""

from __future__ import annotations

import os
from pathlib import Path

from lionagi._errors import ConfigurationError

__all__ = (
    "LionagiHomeNotAbsoluteError",
    "SettingsError",
    "SettingsLocationError",
    "user_settings_path",
)


class SettingsError(ConfigurationError):
    """The user's settings file cannot be used, so what it says about plugins is not known.

    A tool call that needs to know ends its operation with this error, and no model is told it.
    """


class SettingsLocationError(SettingsError):
    """``LIONAGI_HOME`` names a home with no settings file while ``~/.lionagi`` has one.

    Raised instead of reading no settings at all: the file under ``HOME`` is not read while
    ``LIONAGI_HOME`` is set, so carrying on would run every launch on default settings.
    """

    def __init__(self, path: Path, home_path: Path) -> None:
        self.path = path
        self.home_path = home_path
        super().__init__(
            f"LIONAGI_HOME is set, and the settings file it names, {path}, does not exist, but "
            f"{home_path} does. lionagi reads its user settings from {path.parent} alone while "
            f"LIONAGI_HOME is set, so it refuses rather than run without them. Copy {home_path} "
            f"to {path}, or unset LIONAGI_HOME."
        )


class LionagiHomeNotAbsoluteError(SettingsLocationError):
    """``LIONAGI_HOME``, or the home directory where that is not set, is a relative path, so the settings
    file would follow the working directory.

    A relative value resolves against the directory of whichever process reads it, and from a
    project checkout that makes a file inside the project the user's settings, which hold the
    plugin trust records.
    """

    def __init__(self, value: str | None) -> None:
        home = Path.home()
        self.value = value or str(home)
        self.home_path = home / ".lionagi" / "settings.toml"
        self.path = Path(value).expanduser() / "settings.toml" if value else self.home_path
        ConfigurationError.__init__(
            self,
            f"{'LIONAGI_HOME' if value else 'the home directory (HOME)'} is set to {self.value!r}, a "
            f"relative path, so the user settings file {self.path} would be read from whichever "
            "directory a process starts in. lionagi refuses rather than take trusted settings from "
            f"the working directory. Set {'LIONAGI_HOME' if value else 'HOME or LIONAGI_HOME'} to an "
            "absolute path.",
        )


def user_settings_path(*, check: bool = True) -> Path:
    """The user's settings file: ``settings.toml`` in ``LIONAGI_HOME``.

    ``LIONAGI_HOME`` is read when this is called and defaults to ``~/.lionagi``, so without it
    this is ``~/.lionagi/settings.toml``. A home chosen with ``LIONAGI_HOME`` keeps its own
    settings, as it keeps its own store and runs. A message that names the settings file names
    this path, read with ``check=False`` so that naming it never raises.

    Raises, with ``check``:
        LionagiHomeNotAbsoluteError: ``LIONAGI_HOME`` is a relative path after a leading ``~``
            is expanded, or it is not set and the home directory is one.
        SettingsLocationError: ``LIONAGI_HOME`` is set and has no such file, and ``~/.lionagi``
            has one.
    """
    home_path = Path.home() / ".lionagi" / "settings.toml"
    configured = os.environ.get("LIONAGI_HOME")
    path = Path(configured).expanduser() / "settings.toml" if configured else home_path
    if not check:
        return path
    if not path.is_absolute():
        raise LionagiHomeNotAbsoluteError(configured)
    if os.path.lexists(path):
        return path
    if configured and not _is_one_directory(path.parent, home_path.parent):
        if os.path.lexists(home_path):
            raise SettingsLocationError(path, home_path)
    return path


def _is_one_directory(path: Path, home_path: Path) -> bool:
    """Whether ``LIONAGI_HOME`` names the directory of ``~/.lionagi``, directly or through a link.

    The existence checks above read one file at two moments in that case, and a first write
    that creates it between them would otherwise read as a missing file beside an existing one.
    """
    if os.path.abspath(path) == os.path.abspath(home_path):
        return True
    try:
        return os.path.samefile(path, home_path)
    except OSError:
        return False
