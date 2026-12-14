# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Where the Studio daemon reads its bearer token from.

The daemon takes its bearer from one of three places, read once when it starts
(:func:`load_daemon_token`):

- ``LIONAGI_STUDIO_AUTH_TOKEN_FD`` names an open file descriptor the launcher wrote the token
  into, such as the read end of a pipe whose write end it has closed. The daemon reads it to
  its end and closes it.
- ``LIONAGI_STUDIO_AUTH_TOKEN_FILE`` names a regular file, by an absolute path, that the
  daemon's user owns, no other user may read or write, and that has no other hard link. The
  daemon reads it once, and the child sandboxes deny reading it
  (``lionhub.agent.child_sandbox.credential_deny_read``). A platform that cannot check the
  file's owner, permissions and links refuses this source.
- ``LIONAGI_STUDIO_AUTH_TOKEN`` holds the token itself, as before. A start that uses it logs a
  warning naming the other two.

With either of the first two the token never enters the daemon's environment, and a daemon on
Linux also marks itself non-dumpable once it has read the token.
"""

from __future__ import annotations

import ctypes
import errno
import logging
import os
import re
import stat
import sys
import unicodedata

from lionagi._errors import ConfigurationError

__all__ = (
    "TOKEN_ENV",
    "TOKEN_FD_ENV",
    "TOKEN_FILE_ENV",
    "daemon_token",
    "daemon_token_file",
    "load_daemon_token",
)

_log = logging.getLogger(__name__)

TOKEN_ENV = "LIONAGI_STUDIO_AUTH_TOKEN"  # noqa: S105 - a variable name, not a value
TOKEN_FD_ENV = "LIONAGI_STUDIO_AUTH_TOKEN_FD"  # noqa: S105 - a variable name, not a value
TOKEN_FILE_ENV = "LIONAGI_STUDIO_AUTH_TOKEN_FILE"  # noqa: S105 - a variable name, not a value

#: A bearer is a short string. A source longer than this is refused rather than read on.
_MAX_TOKEN_BYTES = 4096
#: ``prctl`` option number, from ``<linux/prctl.h>``.
_PR_SET_DUMPABLE = 4
_DECIMAL = re.compile(r"[0-9]+")

# The token read from a descriptor or a file by the last start, else None. Never the
# environment's value: that one is read live, so a change to the environment is seen.
_loaded: str | None = None


def daemon_token() -> str | None:
    """The bearer this daemon requires, or None when it runs without one.

    The token read at startup from a descriptor or a file when there was one, else
    ``LIONAGI_STUDIO_AUTH_TOKEN`` as the environment holds it now.
    """
    if _loaded is not None:
        return _loaded
    return os.environ.get(TOKEN_ENV) or None


def daemon_token_file() -> str | None:
    """The absolute path ``LIONAGI_STUDIO_AUTH_TOKEN_FILE`` names, or None when it names none.

    A relative value is made absolute against the working directory, so a sandbox that denies
    reading the file names the same file a daemon started here would refuse to read.
    """
    path = os.environ.get(TOKEN_FILE_ENV)
    if not path:
        return None
    return os.path.abspath(path)


def load_daemon_token() -> None:
    """Read the bearer from the source the environment names, before the daemon serves.

    Raises:
        ConfigurationError: more than one source is set, or the one set cannot be used: the
            descriptor is not open, is a terminal or a directory, or cannot be read; the file
            is not a regular file reached without a link, is not the daemon user's own, other
            users may read or write it, or it has another hard link, or this platform cannot
            check those; or the token is empty, too long, or holds whitespace or a control
            character. No text of a refusal carries the token.
    """
    global _loaded
    _loaded = None
    descriptor = os.environ.get(TOKEN_FD_ENV) or None
    path = os.environ.get(TOKEN_FILE_ENV) or None
    in_environment = os.environ.get(TOKEN_ENV)
    if descriptor and path:
        raise ConfigurationError(
            f"Both {TOKEN_FD_ENV} and {TOKEN_FILE_ENV} are set: give the daemon its bearer one way"
        )
    if (descriptor or path) and in_environment:
        raise ConfigurationError(
            f"{TOKEN_ENV} is set together with {TOKEN_FD_ENV if descriptor else TOKEN_FILE_ENV}: "
            "give the daemon its bearer one way"
        )
    if descriptor:
        _loaded = _token_text(_read_descriptor(descriptor), TOKEN_FD_ENV)
    elif path:
        _loaded = _token_text(_read_file(path), TOKEN_FILE_ENV)
    elif in_environment:
        _token_text(in_environment, TOKEN_ENV)
        _log.warning(
            "The bearer token was read from %s in the daemon's environment. %s (an open "
            "descriptor) or %s (a file only this user can read) keeps it out of the "
            "environment.",
            TOKEN_ENV,
            TOKEN_FD_ENV,
            TOKEN_FILE_ENV,
        )
    if _loaded is not None:
        _mark_non_dumpable()


def _read_descriptor(value: str) -> bytes:
    if _DECIMAL.fullmatch(value) is None:
        raise ConfigurationError(f"{TOKEN_FD_ENV} must be a file descriptor number")
    fd = int(value)
    try:
        mode = os.fstat(fd).st_mode
    except OSError:
        raise ConfigurationError(
            f"{TOKEN_FD_ENV} names descriptor {fd}, which is not open in the daemon"
        ) from None
    try:
        if stat.S_ISDIR(mode):
            raise ConfigurationError(f"{TOKEN_FD_ENV} names descriptor {fd}, a directory")
        if os.isatty(fd):
            raise ConfigurationError(
                f"{TOKEN_FD_ENV} names descriptor {fd}, a terminal: pass the bearer through "
                "a pipe or a file"
            )
        try:
            return _read_bounded(fd, TOKEN_FD_ENV)
        except OSError as exc:
            raise ConfigurationError(
                f"{TOKEN_FD_ENV} names descriptor {fd}, which cannot be read "
                f"({exc.strerror or type(exc).__name__})"
            ) from None
    finally:
        os.close(fd)


def _read_file(path: str) -> bytes:
    if not os.path.isabs(path):
        raise ConfigurationError(f"{TOKEN_FILE_ENV} must name the file by an absolute path")
    nofollow = getattr(os, "O_NOFOLLOW", None)
    if nofollow is None or not hasattr(os, "geteuid"):
        # Without both, neither a link at the last step nor the file's owner and
        # permissions can be checked, so the file could not be known to be private.
        raise ConfigurationError(
            f"{TOKEN_FILE_ENV} is not supported on this platform, which cannot check the "
            f"file's owner, permissions and links: use {TOKEN_FD_ENV}"
        )
    # No link at the last step, and a FIFO cannot hold the open.
    flags = os.O_RDONLY | nofollow | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ConfigurationError(
                f"{TOKEN_FILE_ENV} names a symbolic link: name the file itself"
            ) from None
        raise ConfigurationError(
            f"{TOKEN_FILE_ENV} names a file that cannot be opened "
            f"({exc.strerror or type(exc).__name__})"
        ) from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ConfigurationError(f"{TOKEN_FILE_ENV} must name a regular file")
        if info.st_uid != os.geteuid():
            raise ConfigurationError(
                f"{TOKEN_FILE_ENV} names a file another user owns: the daemon reads its "
                "bearer only from a file of its own user"
            )
        if info.st_mode & 0o077:
            raise ConfigurationError(
                f"{TOKEN_FILE_ENV} names a file other users may read or write "
                f"(mode {stat.S_IMODE(info.st_mode):o}): make it readable by its owner "
                "alone, as chmod 600 does"
            )
        if info.st_nlink != 1:
            # The child sandboxes deny reading the named path. Another name for the same
            # file would not be denied.
            raise ConfigurationError(
                f"{TOKEN_FILE_ENV} names a file with {info.st_nlink} hard links: the sandboxes "
                "deny reading the named path, so the file may have no other name"
            )
        try:
            return _read_bounded(fd, TOKEN_FILE_ENV)
        except OSError as exc:
            raise ConfigurationError(
                f"{TOKEN_FILE_ENV} names a file that cannot be read "
                f"({exc.strerror or type(exc).__name__})"
            ) from None
    finally:
        os.close(fd)


def _read_bounded(fd: int, source: str) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = os.read(fd, _MAX_TOKEN_BYTES + 1 - total)
        if not chunk:
            return b"".join(chunks)
        chunks.append(chunk)
        total += len(chunk)
        if total > _MAX_TOKEN_BYTES:
            raise ConfigurationError(
                f"{source} holds more than {_MAX_TOKEN_BYTES} bytes, more than a bearer token"
            )


def _token_text(data: bytes | str, source: str) -> str:
    if isinstance(data, str):
        # Requests use the environment value verbatim, including any final newline.
        text = data
    else:
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            raise ConfigurationError(f"The bearer {source} names is not UTF-8 text") from None
        # An editor or pipe writer may leave one line ending after the token.
        if text.endswith("\r\n"):
            text = text[:-2]
        elif text.endswith("\n"):
            text = text[:-1]
    if not text:
        raise ConfigurationError(f"The bearer {source} names is empty")
    if any(ch.isspace() or unicodedata.category(ch).startswith("C") for ch in text):
        raise ConfigurationError(
            f"The bearer {source} names holds whitespace or a control character"
        )
    return text


def _mark_non_dumpable() -> None:
    if not sys.platform.startswith("linux"):
        return
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        failed = libc.prctl(_PR_SET_DUMPABLE, 0, 0, 0, 0) != 0
    except (OSError, AttributeError) as exc:
        _log.warning("Could not mark the daemon non-dumpable: %s", type(exc).__name__)
        return
    if failed:
        _log.warning("Could not mark the daemon non-dumpable: %s", os.strerror(ctypes.get_errno()))
