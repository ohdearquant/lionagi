# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""A completion marker: a file under a run's working directory that holds a line of text
until the run's task is done (ADR-0108 Amendment 3).

`li agent` checks the marker each time a turn ends normally. While it is present, the run
takes another turn on the same branch, up to ``max_continuations`` of them. A run whose
marker is still present after the last one ends ``completed_empty`` with the reason
``run.completed_empty.marker_present``.
"""

from __future__ import annotations

import os
import stat
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

from lionagi._errors import ConfigurationError

__all__ = (
    "CLEARED",
    "MARKER_READ_BYTES",
    "MAX_CONTINUATIONS",
    "MAX_MARKER_TEXT_CHARS",
    "MISSING",
    "OUTSIDE",
    "PRESENT",
    "CompletionMarker",
    "CompletionMarkerPresentError",
    "check_marker",
    "continuation_prompt",
    "resolve_completion_marker",
)

#: The most continuations one run may take.
MAX_CONTINUATIONS = 5
#: The longest marker text, in characters.
MAX_MARKER_TEXT_CHARS = 200
#: How much of the marker file a check reads.
MARKER_READ_BYTES = 1024 * 1024

#: The file exists under the working directory and does not hold the text.
CLEARED = "cleared"
#: The file holds the text.
PRESENT = "present"
#: No readable regular file is at the path.
MISSING = "missing"
#: The path resolves outside the working directory, so the file is not read.
OUTSIDE = "outside"

_FIELDS = ("file", "text", "max_continuations")
_FLAGS = {
    "file": "--completion-file",
    "text": "--completion-marker",
    "max_continuations": "--max-continuations",
}

# Unicode categories neither the file nor the text may hold: control (Cc), format (Cf) and
# surrogate (Cs) characters, and the line (Zl) and paragraph (Zp) separators. Both values are
# printed to the operator's terminal and log, and the file name is written into the
# continuation prompt, where such a character can rewrite or split a line. A lone surrogate
# has no UTF-8 form, so a text holding one could never match a file read as UTF-8.
_REFUSED_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Zl", "Zp"})


def _refused_char(value: str) -> str | None:
    """The first character of *value* in a refused category, or None."""
    for ch in value:
        if unicodedata.category(ch) in _REFUSED_CATEGORIES:
            return ch
    return None


@dataclass(frozen=True)
class CompletionMarker:
    """A validated completion marker for one run."""

    file: str
    text: str
    max_continuations: int

    def as_dict(self) -> dict[str, Any]:
        return {"file": self.file, "text": self.text, "max_continuations": self.max_continuations}


class CompletionMarkerPresentError(Exception):
    """The end of a run whose marker was not cleared.

    Never raised. A run hands it to its teardown as the run's terminal exception, so every
    place that resolves the run's reason from its status and exception names
    ``run.completed_empty.marker_present`` rather than ``run.completed_empty.no_evidence``.
    """

    def __init__(self, marker: CompletionMarker, final_state: str, continuations: int) -> None:
        self.marker = marker
        self.final_state = final_state
        self.continuations = continuations
        super().__init__(
            f"The completion marker was not cleared after {continuations} "
            f"continuation{'' if continuations == 1 else 's'}: {_describe(marker, final_state)}."
        )


def _describe(marker: CompletionMarker, state: str) -> str:
    if state == MISSING:
        return f"{marker.file} is missing"
    if state == OUTSIDE:
        return f"{marker.file} resolves outside the working directory"
    return f'{marker.file} still contains "{marker.text}"'


def _refuse(where: str, message: str) -> ConfigurationError:
    return ConfigurationError(f"completion marker ({where}): {message}")


def resolve_completion_marker(
    flags: Mapping[str, Any] | None,
    profile_value: Any = None,
    *,
    profile_name: str | None = None,
) -> CompletionMarker | None:
    """The run's completion marker from its flags and its profile, or None when neither sets one.

    *flags* maps ``file``, ``text`` and ``max_continuations`` to the value each flag was given,
    None for a flag not given. *profile_value* is the profile's ``completion_marker`` mapping.
    A flag wins over the profile's value for the same field. The merged settings are refused
    with ``ConfigurationError`` when they name no file, a file that is absolute or climbs with
    ``..``, a text that is empty, longer than 200 characters or more than one line, a file or
    text holding a control, format or surrogate character or a line or paragraph separator, or a
    count outside 0 to 5.
    """
    where = f"agent profile {profile_name!r}" if profile_name else "flags"
    merged: dict[str, Any] = {}
    if profile_value is not None:
        if not isinstance(profile_value, Mapping):
            raise _refuse(
                where, "completion_marker must be a mapping of file, text and max_continuations"
            )
        unknown = sorted(str(key) for key in profile_value if key not in _FIELDS)
        if unknown:
            raise _refuse(where, f"completion_marker has unknown keys: {', '.join(unknown)}")
        merged.update({key: value for key, value in profile_value.items() if value is not None})
    given = {key: value for key, value in (flags or {}).items() if value is not None}
    merged.update(given)
    if given and profile_value is not None:
        where = f"{where} and flags"
    if not merged and profile_value is None:
        return None

    file = merged.get("file")
    if file is None:
        raise _refuse(where, f"no file is named; give {_FLAGS['file']} or completion_marker.file")
    if not isinstance(file, str) or not file.strip():
        raise _refuse(where, "the file must be a non-empty relative path")
    if (refused := _refused_char(file)) is not None:
        raise _refuse(
            where,
            f"the file path holds {refused!r}; it takes no control, format or surrogate "
            "character and no line or paragraph separator",
        )
    posix, windows = PurePosixPath(file), PureWindowsPath(file)
    if posix.is_absolute() or windows.is_absolute() or windows.drive:
        raise _refuse(where, f"the file must be relative to the working directory, not {file!r}")
    if ".." in posix.parts or ".." in windows.parts:
        raise _refuse(where, f"the file may not climb with '..': {file!r}")
    if not posix.parts:
        raise _refuse(where, f"the file path names no file: {file!r}")

    text = merged.get("text")
    if text is None:
        raise _refuse(where, f"no text is named; give {_FLAGS['text']} or completion_marker.text")
    if not isinstance(text, str) or not text.strip():
        raise _refuse(where, "the text must be a non-empty line")
    if "\n" in text or "\r" in text:
        raise _refuse(where, "the text must be one line")
    if (refused := _refused_char(text)) is not None:
        raise _refuse(
            where,
            f"the text holds {refused!r}; it takes no control, format or surrogate character "
            "and no line or paragraph separator",
        )
    if len(text) > MAX_MARKER_TEXT_CHARS:
        raise _refuse(
            where,
            f"the text is {len(text)} characters; at most {MAX_MARKER_TEXT_CHARS} are allowed",
        )

    count = merged.get("max_continuations", 1)
    if isinstance(count, bool) or not isinstance(count, int):
        raise _refuse(where, f"max_continuations must be a whole number, not {count!r}")
    if not 0 <= count <= MAX_CONTINUATIONS:
        raise _refuse(where, f"max_continuations must be 0 to {MAX_CONTINUATIONS}, not {count}")
    return CompletionMarker(file=file, text=text, max_continuations=count)


#: Whether this platform opens a file relative to a directory descriptor without following a
#: link, so the check can walk the resolved path one component at a time.
_OPENS_BY_COMPONENT = (
    os.open in os.supports_dir_fd and hasattr(os, "O_NOFOLLOW") and hasattr(os, "O_DIRECTORY")
)


def _open_resolved(root_fd: int | None, root: Path, target: Path) -> int:
    """A descriptor of *target*, a resolved path under the resolved *root*, opened to read.

    The file is opened without waiting and, where the platform has ``O_NOFOLLOW``, without
    following a link at its last component.
    With *root_fd*, a descriptor of *root* held since before *target* was resolved, the walk
    starts there and opens each directory after it from the one before it without following a
    link, so a link or a non-directory met on the way, which the resolved path did not hold,
    raises ``OSError``. *root_fd* stays open. Without it *target* is opened as one path.
    Raises ``OSError`` when nothing opens.
    """
    file_flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
    if root_fd is None:
        return os.open(target, file_flags)
    parts = target.relative_to(root).parts
    if not parts:
        # A link to the working directory itself: a directory, not a marker file.
        raise IsADirectoryError(str(target))
    fd = root_fd
    try:
        for part in parts[:-1]:
            parent = fd
            fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
            if parent != root_fd:
                os.close(parent)
        return os.open(parts[-1], file_flags, dir_fd=fd)
    finally:
        if fd != root_fd:
            os.close(fd)


def check_marker(marker: CompletionMarker, cwd: str | Path) -> str:
    """Which of CLEARED, PRESENT, MISSING and OUTSIDE holds for *marker* under *cwd* now.

    The path is resolved, symbolic links included, before anything is read, and a path that
    resolves outside *cwd* is not read at all. The first 1 MiB of the file is read as UTF-8
    with errors replaced. A path that cannot be resolved or read, or that is not a regular
    file, counts as MISSING: no readable file was there to show the marker cleared. The file is
    opened without waiting, so a pipe or device at the path cannot hold the check, and the run's
    deadline with it. Where the platform allows, *cwd* is opened before the path is resolved
    and the open walks the resolved path from that descriptor without following a link, so a
    link put in place of a directory after the resolve counts as MISSING, and a directory put
    at *cwd* or above it after the open is never read. That open is by path and follows links,
    so a directory or a link put at *cwd* or above it between its resolve and the open is the
    one read. Elsewhere neither is caught, and the read then decides only whether the run
    continues (ADR-0108 Amendment 3, Check).
    """
    root = Path(cwd).resolve()
    root_fd = None
    if _OPENS_BY_COMPONENT:
        try:
            root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
        except OSError:
            return MISSING
    try:
        return _read_state(marker, root_fd, root)
    finally:
        if root_fd is not None:
            os.close(root_fd)


def _read_state(marker: CompletionMarker, root_fd: int | None, root: Path) -> str:
    """The state :func:`check_marker` reports, the working directory held as *root_fd*."""
    try:
        target = (root / marker.file).resolve()
    except (OSError, RuntimeError):
        # A loop of symbolic links resolves to no file.
        return MISSING
    if not target.is_relative_to(root):
        return OUTSIDE
    try:
        fd = _open_resolved(root_fd, root, target)
    except OSError:
        return MISSING
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return MISSING
        with os.fdopen(fd, "rb", closefd=False) as stream:
            data = stream.read(MARKER_READ_BYTES)
    except OSError:
        return MISSING
    finally:
        os.close(fd)
    return PRESENT if marker.text in data.decode("utf-8", errors="replace") else CLEARED


def continuation_prompt(marker: CompletionMarker, state: str) -> str:
    """The fixed instruction of a continuation turn, naming only the run's own settings."""
    if state == PRESENT:
        head = f'The task is not finished: {marker.file} still contains "{marker.text}".'
    else:
        # MISSING and OUTSIDE: no file the run can read is at the path.
        head = f"The task is not finished: {marker.file} is missing."
    return (
        f"{head} Continue the task now. Do not stop to report progress; reply only when "
        f'{marker.file} no longer contains "{marker.text}".'
    )
