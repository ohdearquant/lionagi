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
from lionagi._paths import LionagiHomeRelativeError, is_account_home, is_account_lionagi_dir

__all__ = (
    "LionagiHomeNotAbsoluteError",
    "SettingsLocationError",
    "check_project_settings_file",
    "find_project_settings_file",
    "load_global_settings_layer",
    "load_project_settings_layer",
    "load_settings",
    "merge_settings_layers",
    "project_search_dirs",
    "project_search_root",
    "settings_layers",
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


class LionagiHomeNotAbsoluteError(LionagiHomeRelativeError, SettingsLocationError):
    """``LIONAGI_HOME``, or the home directory where that is not set, is a relative path, so the
    settings file would follow the working directory.

    A relative value resolves against the directory of whichever process reads it, and from a
    project checkout that makes a file inside the project the user-level settings layer, the
    layer that holds trusted hook commands, plugin trust records and ``secrets.lookup``. It is a
    :class:`SettingsLocationError`, so every reader that refuses rather than run on no settings
    refuses here too, and a :class:`~lionagi._paths.LionagiHomeRelativeError`, so one handler
    catches a relative home whichever state refused it.
    """

    def __init__(self, value: str | None) -> None:
        self.value = value or str(Path.home())
        self.home = Path(value).expanduser() if value else Path.home() / ".lionagi"
        self.what = "the user settings file"
        self.path = self.home / "settings.yaml"
        self.home_path = Path.home() / ".lionagi" / "settings.yaml"
        ConfigurationError.__init__(
            self,
            f"{'LIONAGI_HOME' if value else 'the home directory (HOME)'} is set to {self.value!r}, a "
            f"relative path, so the user settings file {self.path} would be read from whichever "
            "directory a process starts in. lionagi refuses rather than take trusted settings from "
            f"the working directory. Set {'LIONAGI_HOME' if value else 'HOME or LIONAGI_HOME'} to an "
            "absolute path.",
        )


def user_settings_path(*, check: bool = True) -> Path:
    """The user-level settings file: ``settings.yaml`` in ``LIONAGI_HOME``.

    ``LIONAGI_HOME`` is read when this is called and defaults to ``~/.lionagi``, so without it
    this is ``~/.lionagi/settings.yaml``. A home chosen with ``LIONAGI_HOME`` keeps its own
    settings, as it keeps its own store and runs. A message that names the settings file names
    this path, read with ``check=False`` so that naming it never raises.

    Raises:
        LionagiHomeNotAbsoluteError: ``check`` is true and ``LIONAGI_HOME`` is a relative path
            after a leading ``~`` is expanded, or it is not set and the home directory is one.
        SettingsLocationError: ``check`` is true, ``LIONAGI_HOME`` is set, its ``settings.yaml``
            does not exist and ``~/.lionagi/settings.yaml`` does.
    """
    home_path = Path.home() / ".lionagi" / "settings.yaml"
    configured = os.environ.get("LIONAGI_HOME")
    path = Path(configured).expanduser() / "settings.yaml" if configured else home_path
    if check and not path.is_absolute():
        raise LionagiHomeNotAbsoluteError(configured)
    if not configured:
        return path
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


def project_search_root() -> Path | None:
    """The directory the project-settings search stops at, or ``None`` for the default bound.

    Read from ``LIONAGI_PROJECT_SEARCH_ROOT`` on every call and returned with its links
    resolved. Unset or empty means the search stops where :func:`project_search_dirs`
    describes; ``/`` lets it reach every parent directory.

    Raises:
        ConfigurationError: the value is not an absolute path to an existing directory. A
            bound that cannot be applied is refused rather than read as no bound.
    """
    configured = os.environ.get("LIONAGI_PROJECT_SEARCH_ROOT")
    if not configured:
        return None
    path = Path(configured)
    if not path.is_absolute() or not path.is_dir():
        raise ConfigurationError(
            f"LIONAGI_PROJECT_SEARCH_ROOT must be an absolute path to an existing directory, "
            f"not {configured!r}. Set it to / to let the project-settings search reach every "
            f"parent directory, or unset it for the default bound."
        )
    return path.resolve()


def project_search_dirs(project_dir: str | Path | None) -> tuple[Path, ...]:
    """The directories the project-settings search examines, nearest first.

    Without a search root, the run's directory and its parents up to and including the
    nearest one that holds a ``.git`` entry, a directory or a file, so a worktree or a
    submodule is a bound of its own; or up to the account home, the one the password
    database names, when the walk reaches it first. A run directory that is in neither has
    only its own directory examined. Under a search root, the run's directory and its parents
    up to and including the root, compared after resolving links; none when the run's
    directory is outside the root.
    """
    search_root = project_search_root()
    if search_root is None:
        # Absolute before the walk: a relative path's parents end at '.', so the search would
        # stop short of the working directory's own parents. abspath also removes a '..' with
        # the name before it, as text and without reading the filesystem, so 'link/..' is the
        # directory holding 'link'; it keeps links as written, as this walk always has.
        root = Path(os.path.abspath(project_dir)) if project_dir else Path.cwd()
        walk = (root, *root.parents)
        for index, parent in enumerate(walk):
            if os.path.lexists(parent / ".git") or is_account_home(parent):
                return walk[: index + 1]
        return (root,)
    # Under a root the directory is resolved as written, so a '..' after a link leads to the
    # parent of the link's target, the directory the run is in, wherever that is.
    start = (Path(project_dir) if project_dir else Path.cwd()).resolve()
    if start != search_root and search_root not in start.parents:
        return ()
    dirs: list[Path] = []
    for parent in (start, *start.parents):
        dirs.append(parent)
        if parent == search_root:
            break
    return tuple(dirs)


def find_project_settings_file(project_dir: str | Path | None = None) -> Path | None:
    """Path of the nearest project settings file, or ``None`` when there is none.

    The account home's own ``.lionagi`` directory holds the global layer, so reaching it ends
    the search with no project file. So does reaching the global settings file itself, the one
    ``user_settings_path`` names, compared as a file rather than by spelling: with ``HOME`` and
    ``LIONAGI_HOME`` pointed into the directory a run starts in, that file is the global layer
    and is not read a second time as the project layer. The search stops at the nearest
    directory holding ``.git``, else at the account home, else at the run's directory (see
    :func:`project_search_dirs`); ``LIONAGI_PROJECT_SEARCH_ROOT`` replaces that bound (see
    :func:`project_search_root`). An entry at the nearest ``.lionagi/settings.yaml`` that is
    not a readable file, a dangling link included, is returned rather than passed over, so
    reading it fails instead of a farther file being read. So is a file inside the search root
    that resolves outside it: this returns its path, and reading it fails.
    """
    global_file = user_settings_path(check=False)
    for parent in project_search_dirs(project_dir):
        candidate = parent / ".lionagi" / "settings.yaml"
        if _layer_entry_present(candidate):
            if is_account_lionagi_dir(candidate.parent) or _same_file(candidate, global_file):
                return None
            return candidate
    return None


def _same_file(path: Path, other: Path) -> bool:
    # Identity, not spelling; a path that cannot be compared, a dangling link included,
    # is not the other file.
    try:
        return os.path.samefile(path, other)
    except OSError:
        return False


def _refuse_link_out_of_search_root(candidate: Path) -> None:
    """Refuse a project settings file that resolves outside ``LIONAGI_PROJECT_SEARCH_ROOT``.

    The search found *candidate* inside the root, through a link at the file or at its
    ``.lionagi`` directory that leads out of it. Reading it would take settings from outside
    the root, and passing over it would read a farther file instead, so it is a read failure
    that names both paths.
    """
    search_root = project_search_root()
    if search_root is None:
        return
    resolved = Path(os.path.realpath(candidate))
    if resolved == search_root or search_root in resolved.parents:
        return
    raise ConfigurationError(
        f"The project settings file {candidate} resolves to {resolved}, outside "
        f"LIONAGI_PROJECT_SEARCH_ROOT ({search_root}). It is the nearest project settings file, "
        f"so the search stops there and nothing farther is read. Point the link inside the "
        f"root, or remove it."
    )


def _project_settings_file_to_read(project_dir: str | Path | None) -> Path | None:
    """The nearest project settings file, once the refusals every reader shares have passed.

    :func:`load_project_settings_layer` and :func:`load_settings` both take the project layer
    through this, so neither reads it where the other refuses. A link out of
    ``LIONAGI_PROJECT_SEARCH_ROOT`` raises ``ConfigurationError``. A run the MCP server started
    takes the file only from a trusted ``.lionagi`` directory (ADR-0088 Amendment 2) and raises
    ``UntrustedLionagiDirError`` otherwise; ungated, that check does nothing.
    """
    candidate = find_project_settings_file(project_dir)
    if candidate is None:
        return None
    check_project_settings_file(candidate)
    return candidate


def check_project_settings_file(candidate: Path) -> None:
    """Refuse a project settings file that every reader of it refuses.

    A file that a link takes outside ``LIONAGI_PROJECT_SEARCH_ROOT`` raises
    ``ConfigurationError``. In a run the MCP server started, a file whose ``.lionagi``
    directory is not trusted raises ``UntrustedLionagiDirError`` (ADR-0088 Amendment 2);
    ungated, that check does nothing. A reader that opens the file itself, rather than
    through :func:`load_project_settings_layer`, calls this first.
    """
    _refuse_link_out_of_search_root(candidate)
    from lionagi._lionagi_dir_trust import check_lionagi_dir

    check_lionagi_dir("project settings", candidate, candidate.parent)


def load_project_settings_layer(project_dir: str | Path | None = None) -> Any:
    """Read the nearest project layer without merging it with global settings.

    The file is refused as :func:`load_settings` refuses it: in a run the MCP server started,
    a project ``.lionagi`` directory that is not trusted raises ``UntrustedLionagiDirError``.
    """
    candidate = _project_settings_file_to_read(project_dir)
    if candidate is None:
        return {}
    return _read_layer(candidate)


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
    merged, _sources = merge_settings_layers(
        settings_layers(project_dir, include_project=include_project)
    )
    return merged


def settings_layers(
    project_dir: str | Path | None, *, include_project: bool
) -> list[tuple[Path, Any]]:
    """The layers :func:`load_settings` merges, in merge order, each with its file.

    The project layer is found by :func:`find_project_settings_file`, the one search every
    reader of that layer uses. The account home's own file is the global layer, read through
    ``LIONAGI_HOME`` or not at all; as the nearest file it still ends the search, so excluding
    it never promotes a farther one.
    """
    user_path = user_settings_path()
    layers: list[tuple[Path, Any]] = [(user_path, _read_layer(user_path) or {})]
    if not include_project:
        return layers
    candidate = _project_settings_file_to_read(project_dir)
    if candidate is not None:
        with open(candidate) as f:
            layers.append((candidate, yaml.safe_load(f) or {}))
    return layers


def merge_settings_layers(
    layers: list[tuple[Path, Any]],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Merge *layers* in order, and record the file behind each part of the result.

    The one merge :func:`load_settings` uses, so a reader that names where a setting came
    from reads the value a run uses rather than working the files out again. The rules are
    ``deep_merge(mutate=True)``'s: mappings merge key by key, two lists concatenate, and
    anything else replaces, which ``tests/test_settings_merge.py`` holds it to. The record has
    the value's shape: a mapping for each mapping, a
    list holding one file per element for each list, and a file for anything else.
    """
    merged: dict[str, Any] = {}
    sources: dict[str, Any] = {}
    for path, layer in layers:
        _merge_layer(merged, sources, layer, str(path))
    return merged, sources


def _merge_layer(base: dict, base_sources: dict, override: dict, file: str) -> None:
    for key, value in override.items():
        current = base.get(key)
        if key in base and isinstance(current, dict) and isinstance(value, dict):
            _merge_layer(current, base_sources[key], value, file)
        elif key in base and isinstance(current, list) and isinstance(value, list):
            base[key] = current + value
            base_sources[key] = [*base_sources[key], *([file] * len(value))]
        else:
            base[key] = value
            base_sources[key] = _sources_of(value, file)


def _sources_of(value: Any, file: str) -> Any:
    """The source record for *value*, taken whole from *file*."""
    if isinstance(value, dict):
        return {key: _sources_of(item, file) for key, item in value.items()}
    if isinstance(value, list):
        return [file] * len(value)
    return file
