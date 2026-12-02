# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Read global settings and the nearest project settings without wiring agent hooks."""

from __future__ import annotations

import os
from pathlib import Path
from stat import S_ISLNK, S_ISREG
from typing import Any

import yaml

from lionagi._errors import ConfigurationError
from lionagi._paths import is_account_lionagi_dir
from lionagi.libs.nested import deep_merge as _deep_merge_impl

__all__ = (
    "SettingsLocationError",
    "find_project_settings_file",
    "load_global_settings_layer",
    "load_project_settings_layer",
    "load_settings",
    "user_settings_path",
)


class SettingsLocationError(ConfigurationError):
    """``LIONAGI_HOME`` names a home with no settings file while ``~/.lionagi`` has one.

    Raised instead of reading no settings at all: the file under ``HOME`` is not read while
    ``LIONAGI_HOME`` is set, so carrying on would run every launch on default settings.
    """

    def __init__(self, path: Path, home_path: Path) -> None:
        self.path = path
        self.home_path = home_path
        super().__init__(
            f"LIONAGI_HOME is set, and the settings file it names, {path}, does not exist, but "
            f"{home_path} does. lionagi reads its user settings from {path} alone while "
            f"LIONAGI_HOME is set, so it refuses rather than run without them. Copy {home_path} "
            f"to {path}, or unset LIONAGI_HOME."
        )


def user_settings_path(*, check: bool = True) -> Path:
    """The user-level settings file: ``settings.yaml`` in ``LIONAGI_HOME``.

    ``LIONAGI_HOME`` is read when this is called and defaults to ``~/.lionagi``, so without it
    this is ``~/.lionagi/settings.yaml``. A home chosen with ``LIONAGI_HOME`` keeps its own
    settings, as it keeps its own store and runs. A message that names the settings file names
    this path, read with ``check=False`` so that naming it never raises.

    Raises:
        SettingsLocationError: ``check`` is true, ``LIONAGI_HOME`` is set, its ``settings.yaml``
            does not exist and ``~/.lionagi/settings.yaml`` does.
    """
    home_path = Path.home() / ".lionagi" / "settings.yaml"
    configured = os.environ.get("LIONAGI_HOME")
    if not configured:
        return home_path
    path = Path(configured).expanduser() / "settings.yaml"
    if (
        check
        and not os.path.lexists(path)
        and os.path.lexists(home_path)
        and not _is_one_settings_file(path, home_path)
    ):
        raise SettingsLocationError(path, home_path)
    return path


def _is_one_settings_file(path: Path, home_path: Path) -> bool:
    """Whether ``LIONAGI_HOME`` names the directory of ``~/.lionagi``, directly or through a link.

    The two existence checks above read one file at two moments in that case, and a first write
    that creates it between them would otherwise read as a missing file beside an existing one.
    """
    if os.path.abspath(path) == os.path.abspath(home_path):
        return True
    try:
        return os.path.samefile(path.parent, home_path.parent)
    except OSError:
        return False


def _layer_entry_present(path: Path) -> bool:
    """Treat a broken settings symlink as an error, not absent configuration."""
    try:
        path.lstat()
    except NotADirectoryError:
        # An ordinary file at this project's .lionagi entry cannot contain a
        # settings layer. A symlink to a file is an explicit broken directory
        # reference and remains a read failure instead of selecting an ancestor.
        if S_ISREG(path.parent.lstat().st_mode):
            return False
        raise
    except FileNotFoundError:
        # A broken symlink at the settings directory also makes its child
        # appear absent. Check that entry without resolving any higher ancestor.
        try:
            parent = path.parent.lstat()
        except FileNotFoundError:
            return False
        if S_ISLNK(parent.st_mode):
            path.parent.stat()  # A dangling target must remain a read failure.
        return False
    return True


def _read_layer(path: Path) -> Any:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    except FileNotFoundError:
        if _layer_entry_present(path):
            raise
        return {}
    try:
        if not S_ISREG(os.fstat(fd).st_mode):
            raise OSError(f"settings layer {path} is not a regular file")
        with os.fdopen(fd, closefd=False) as stream:
            source = stream.read()
    finally:
        os.close(fd)
    # An empty or comment-only document has no node. An explicit YAML null is
    # a real (invalid for settings) scalar and must not become chosen silence.
    node = yaml.compose(source, Loader=yaml.SafeLoader)
    if node is None or (
        node.tag == "tag:yaml.org,2002:null"
        and node.value == ""
        and node.start_mark.index == node.end_mark.index
    ):
        return {}
    return yaml.safe_load(source)


def load_global_settings_layer() -> Any:
    """Read the raw global layer without merging or hiding malformed roots."""
    return _read_layer(user_settings_path())


def find_project_settings_file(project_dir: str | Path | None = None) -> Path | None:
    """Path of the nearest project settings file, or ``None`` when there is none.

    The account home's own ``.lionagi`` directory holds the global layer, so reaching it ends
    the search with no project file.
    """
    root = Path(project_dir) if project_dir else Path.cwd()
    for parent in (root, *root.parents):
        candidate = parent / ".lionagi" / "settings.yaml"
        if _layer_entry_present(candidate):
            if is_account_lionagi_dir(candidate.parent):
                return None
            return candidate
    return None


def load_project_settings_layer(project_dir: str | Path | None = None) -> Any:
    """Read the nearest project layer without merging it with global settings."""
    candidate = find_project_settings_file(project_dir)
    return {} if candidate is None else _read_layer(candidate)


def load_settings(
    project_dir: str | Path | None = None,
    *,
    include_project: bool = True,
) -> dict[str, Any]:
    """Load and merge the user settings file with project-local override; auto-detects cwd.

    The user settings file is ``user_settings_path()``, ``settings.yaml`` in ``LIONAGI_HOME``. It
    is read as ``load_global_settings_layer()`` reads it: an absent file is no settings, and an
    entry that is there but is not a readable regular file (a dangling link, a directory) raises.
    """
    merged: dict[str, Any] = {}

    _deep_merge(merged, _read_layer(user_settings_path()) or {})

    if not include_project:
        return merged

    project_root = Path(project_dir) if project_dir else Path.cwd()
    for parent in [project_root, *project_root.parents]:
        candidate = parent / ".lionagi" / "settings.yaml"
        if candidate.is_file():
            # The account home's own file is the global layer, read above through
            # LIONAGI_HOME or not at all. As the nearest file it still ends the search, so
            # excluding it never promotes a farther one.
            if not is_account_lionagi_dir(candidate.parent):
                # A run the MCP server started takes this layer only from a trusted
                # directory (ADR-0088 Amendment 2); ungated, this does nothing.
                from lionagi._lionagi_dir_trust import check_lionagi_dir

                check_lionagi_dir("project settings", candidate, candidate.parent)
                with open(candidate) as f:
                    local_settings = yaml.safe_load(f) or {}
                _deep_merge(merged, local_settings)
            break

    return merged


def _deep_merge(base: dict, override: dict) -> dict:
    return _deep_merge_impl(base, override, mutate=True)
