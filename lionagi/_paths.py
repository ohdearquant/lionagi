# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Where lionagi's own directories are. It imports the standard library alone."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

__all__ = (
    "LIONAGI_HOME",
    "find_lionagi_dirs",
    "is_account_lionagi_dir",
    "is_user_lionagi_dir",
)

LIONAGI_HOME: Path = Path(os.environ.get("LIONAGI_HOME") or Path.home() / ".lionagi").expanduser()


def _account_home() -> Path | None:
    """The home directory the password database names for this process's user, whatever ``$HOME`` says.

    None where there is no password database (Windows), no entry for the uid (a container, say), or
    an entry whose home is empty or relative: an empty one reads as the working directory, and the
    project's own `.lionagi` would pass for the account's.
    """
    try:
        import pwd

        home = pwd.getpwuid(os.getuid()).pw_dir
    except (ImportError, KeyError):
        return None
    return Path(home) if isinstance(home, str) and os.path.isabs(home) else None


def _same_directory(path: Path, other: Path) -> bool:
    # Identity, not spelling: a symlinked parent, a symlinked `.lionagi` or a
    # case variant on a case-insensitive volume all name the same directory.
    try:
        return os.path.samefile(path, other)
    except OSError:
        return False


def is_account_lionagi_dir(directory: Path) -> bool:
    """Whether *directory* is the `.lionagi` of the account's home, by any spelling. Never, where that home is unknown."""
    home = _account_home()
    return home is not None and _same_directory(directory, home / ".lionagi")


def is_user_lionagi_dir(directory: Path) -> bool:
    """Whether *directory* is ``Path.home() / ".lionagi"``, by any spelling."""
    return _same_directory(directory, Path.home() / ".lionagi")


def _find_git_root(cwd: Path) -> Path | None:
    """Git repo root for *cwd* via `git rev-parse --show-toplevel`, or None."""
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],  # noqa: S607
            capture_output=True,
            text=True,
            cwd=str(cwd),
            timeout=5,
        )
    except Exception:  # noqa: BLE001
        return None
    return Path(result.stdout.strip()) if result.returncode == 0 else None


def find_lionagi_dirs(cwd: Path | None = None) -> list[Path]:
    """The `.lionagi/` directories for *cwd*, which is the working directory unless given.

    First those of a project: at the git root, then in *cwd* and each directory above it. The
    account's own is none of them, even where ``$HOME`` names another home. Last ``~/.lionagi``.
    """
    cwd = Path.cwd() if cwd is None else cwd
    dirs: list[Path] = []
    for parent in filter(None, [_find_git_root(cwd), cwd, *cwd.parents]):
        found = parent / ".lionagi"
        if found.is_dir() and found not in dirs and not is_account_lionagi_dir(found):
            dirs.append(found)
    home = Path.home() / ".lionagi"
    if home.is_dir() and home not in dirs:
        dirs.append(home)
    return dirs
