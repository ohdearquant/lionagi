# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Files a leg-host leg is handed: inputs uploaded by digest and placed in its worktree.

A caller uploads each input once to the leg host's blob store, named by its SHA-256, and
names it in a launch by that digest and the relative path it takes in the leg's worktree.
The store sits under the host's own state, outside every worktree, and a leg's sandbox lets
it write none of it. Placing an input never follows a symbolic link the checkout carries and
never replaces a path the checkout has. See docs/guides/remote-legs.md.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import re
import secrets
import stat
import time
from collections import Counter
from collections.abc import AsyncIterator, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

__all__ = (
    "BLOB_RETENTION_SECONDS",
    "MAX_INPUTS",
    "MAX_TOTAL_INPUT_BYTES",
    "BlobTooLargeError",
    "LegFileError",
    "LegInput",
    "StoreFullError",
    "blob_path",
    "blob_size",
    "max_blob_bytes",
    "max_store_bytes",
    "parse_inputs",
    "pin_blobs",
    "place_inputs",
    "refresh_blob",
    "store_blob",
    "sweep_blobs",
    "unpin_blobs",
    "validate_leg_path",
)

_MAX_BLOB_BYTES_ENV = "LIONAGI_STUDIO_LEG_HOST_MAX_BLOB_BYTES"
_DEFAULT_MAX_BLOB_BYTES = 64 * 1024 * 1024
_MAX_STORE_BYTES_ENV = "LIONAGI_STUDIO_LEG_HOST_MAX_STORE_BYTES"
_DEFAULT_MAX_STORE_BYTES = 4 * 1024 * 1024 * 1024

#: The most inputs one launch may name, and the most bytes they may hold together.
MAX_INPUTS = 64
MAX_TOTAL_INPUT_BYTES = 256 * 1024 * 1024

#: A blob no upload, presence check or launch has used for this long is removed.
BLOB_RETENTION_SECONDS = 7 * 24 * 3600
#: An upload's temporary file older than this belongs to an upload that did not finish.
_PART_RETENTION_SECONDS = 24 * 3600
_CHUNK = 1024 * 1024

_DIGEST = re.compile(r"[0-9a-f]{64}")
_COMPONENT = re.compile(r"[A-Za-z0-9._-]{1,255}")
_PART = re.compile(r"\.[0-9a-f]{64}\.[0-9a-f]{16}\.part")
_MAX_PATH_CHARS = 1024
#: Names no component of a leg path may take, compared without regard to case, since the
#: host's file system may not tell ``.GIT`` from ``.git``: git's own directory, and the
#: configuration a leg would load from its tree.
_RESERVED_NAMES = frozenset({".git", ".lionagi", ".mcp.json", ".claude"})

#: Digests a launch being set up or a running leg names, with how many name each. The sweep
#: leaves them, whatever their age.
_pinned: Counter[str] = Counter()


class BlobTooLargeError(ValueError):
    """An upload is larger than one blob may be (HTTP 413)."""


class StoreFullError(ValueError):
    """An upload would take the store past its total size (HTTP 507)."""


class LegFileError(RuntimeError):
    """An input could not be placed in a leg's worktree; the leg fails with this message."""


@dataclass(frozen=True)
class LegInput:
    """One input of a launch: the path it takes in the worktree and the blob it holds."""

    path: str
    sha256: str
    size: int


def _positive_env(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        value = 0
    if value < 1:
        raise ValueError(f"{name} must be a positive integer, got {raw!r}")
    return value


def max_blob_bytes() -> int:
    """The most bytes one blob may hold (default 64 MiB)."""
    return _positive_env(_MAX_BLOB_BYTES_ENV, _DEFAULT_MAX_BLOB_BYTES)


def max_store_bytes() -> int:
    """The most bytes the whole store may hold, unfinished uploads included (default 4 GiB)."""
    return _positive_env(_MAX_STORE_BYTES_ENV, _DEFAULT_MAX_STORE_BYTES)


def validate_leg_path(value: Any, *, field: str) -> str:
    """*value* as a path in a leg's worktree, or ValueError naming *field*.

    A leg path is relative, its components separated by ``/``. Each component is 1 to 255
    letters, digits, ``.``, ``_`` or ``-``, is neither ``.`` nor ``..``, and is none of the
    reserved names in any case. The whole path is at most 1024 characters.
    """
    if not isinstance(value, str) or not value or len(value) > _MAX_PATH_CHARS:
        raise ValueError(
            f"{field} must be a relative path of 1 to {_MAX_PATH_CHARS} characters, got {value!r}"
        )
    for part in value.split("/"):
        if not _COMPONENT.fullmatch(part) or part in (".", ".."):
            raise ValueError(
                f"{field} {value!r}: each part between '/' must be 1 to 255 letters, digits, "
                "'.', '_' or '-', and not '.' or '..'"
            )
        if part.lower() in _RESERVED_NAMES:
            raise ValueError(f"{field} {value!r}: {part!r} is a name a leg's tree may not carry")
    return value


def _check_digest(digest: Any) -> str:
    if not isinstance(digest, str) or not _DIGEST.fullmatch(digest):
        raise ValueError(f"{digest!r} is not a SHA-256 digest (64 lowercase hex characters)")
    return digest


def _blobs_root() -> Path:
    return Path.home() / ".lionagi" / "leg_blobs"


def blob_path(digest: str) -> Path:
    """Where blob *digest* is kept: under the host's own state, never in a worktree."""
    return _blobs_root() / _check_digest(digest)


def blob_size(digest: str) -> int | None:
    """The size of stored blob *digest*, or None when the store holds no regular file by it."""
    try:
        st = os.lstat(blob_path(digest))
    except FileNotFoundError:
        return None
    return st.st_size if stat.S_ISREG(st.st_mode) else None


def refresh_blob(digest: str) -> None:
    """Mark blob *digest* used now, so the sweep counts its age from here."""
    with contextlib.suppress(FileNotFoundError):
        os.utime(blob_path(digest))


def pin_blobs(digests: Iterable[str]) -> None:
    """Keep *digests* from the sweep until :func:`unpin_blobs`, and mark them used now."""
    for digest in digests:
        _pinned[digest] += 1
        refresh_blob(digest)


def unpin_blobs(digests: Iterable[str]) -> None:
    """Release one :func:`pin_blobs` of each of *digests*."""
    for digest in digests:
        _pinned[digest] -= 1
        if _pinned[digest] <= 0:
            del _pinned[digest]


def _store_usage(root: Path) -> int:
    total = 0
    for entry in root.iterdir():
        if _DIGEST.fullmatch(entry.name) or _PART.fullmatch(entry.name):
            with contextlib.suppress(FileNotFoundError):
                total += entry.lstat().st_size
    return total


def sweep_blobs(*, now: float | None = None) -> list[str]:
    """Remove blobs unused for :data:`BLOB_RETENTION_SECONDS`, and abandoned uploads.

    A blob is used when it is uploaded, checked for presence or named by a launch. A digest
    that a launch being set up or a running leg names is kept whatever its age.
    """
    root = _blobs_root()
    if not root.is_dir():
        return []
    now = time.time() if now is None else now
    removed = []
    for entry in sorted(root.iterdir()):
        name = entry.name
        if _DIGEST.fullmatch(name):
            if name in _pinned:
                continue
            limit = BLOB_RETENTION_SECONDS
        elif _PART.fullmatch(name):
            limit = _PART_RETENTION_SECONDS
        else:
            continue
        try:
            if now - entry.lstat().st_mtime > limit:
                entry.unlink()
                removed.append(name)
        except FileNotFoundError:
            continue
    return removed


async def store_blob(digest: str, chunks: AsyncIterator[bytes], *, length: int) -> bool:
    """Store the upload *chunks* as blob *digest*: True when it is new, False when kept.

    *length* is the size the upload declares. The body must be exactly that long and hash to
    *digest*, or nothing is stored; the size limit is enforced on the bytes as they arrive,
    not only on the declared length. A digest already stored is kept as it is, marked used,
    and its body is not read. The upload is written to a temporary file of mode 0600 in the
    store and renamed to its digest only once it checks out, so no partial blob ever carries
    a digest's name.
    """
    path = blob_path(digest)
    cap = max_blob_bytes()
    if length > cap:
        raise BlobTooLargeError(f"a blob is at most {cap} bytes; this upload declares {length}")
    if blob_size(digest) is not None:
        refresh_blob(digest)
        return False
    root = path.parent
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    store_cap = max_store_bytes()
    if _store_usage(root) + length > store_cap:
        raise StoreFullError(
            f"the leg host's blob store holds at most {store_cap} bytes; this upload would "
            "take it past that"
        )
    part = root / f".{digest}.{secrets.token_hex(8)}.part"
    fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    hasher = hashlib.sha256()
    received = 0
    try:
        with os.fdopen(fd, "wb") as handle:
            async for chunk in chunks:
                received += len(chunk)
                # The declared length is within the cap, so stopping here also holds the
                # bytes received to the cap, whatever the body goes on to send.
                if received > length:
                    raise ValueError(f"the body is longer than its declared {length} bytes")
                hasher.update(chunk)
                handle.write(chunk)
        if received != length:
            raise ValueError(f"the body is {received} bytes, not its declared {length}")
        if hasher.hexdigest() != digest:
            raise ValueError(f"the body hashes to {hasher.hexdigest()}, not {digest}")
        os.replace(part, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(part)
        raise
    return True


def _collides(folded: str, other: str) -> bool:
    return folded == other or folded.startswith(other + "/") or other.startswith(folded + "/")


def parse_inputs(raw: Any) -> tuple[LegInput, ...]:
    """A launch's ``action_inputs``, checked; raises ValueError (a 422) on the first refusal.

    Each entry is ``{"path": <leg path>, "sha256": <digest>}`` naming a blob already
    uploaded. No two paths may be the same, or one a directory of the other, in any case.
    """
    if raw in (None, []):
        return ()
    if not isinstance(raw, list):
        raise ValueError("action_inputs must be a list of {path, sha256}")
    if len(raw) > MAX_INPUTS:
        raise ValueError(f"action_inputs names {len(raw)} inputs; a launch takes {MAX_INPUTS}")
    inputs: list[LegInput] = []
    seen: dict[str, str] = {}
    total = 0
    for entry in raw:
        if not isinstance(entry, dict) or set(entry) != {"path", "sha256"}:
            raise ValueError("each entry of action_inputs must have exactly 'path' and 'sha256'")
        path = validate_leg_path(entry["path"], field="action_inputs path")
        try:
            digest = _check_digest(entry["sha256"])
        except ValueError as exc:
            raise ValueError(f"action_inputs {path!r}: {exc}") from None
        folded = path.lower()
        for other, original in seen.items():
            if _collides(folded, other):
                raise ValueError(f"action_inputs {path!r} collides with {original!r}")
        size = blob_size(digest)
        if size is None:
            raise ValueError(
                f"action_inputs {path!r}: blob {digest} has not been uploaded to this host"
            )
        total += size
        if total > MAX_TOTAL_INPUT_BYTES:
            raise ValueError(f"action_inputs hold more than {MAX_TOTAL_INPUT_BYTES} bytes together")
        seen[folded] = path
        inputs.append(LegInput(path=path, sha256=digest, size=size))
    return tuple(inputs)


def _open_dir(name: str, parent_fd: int) -> int:
    """Open directory *name* under *parent_fd* without following a link, making it if absent."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        return os.open(name, flags, dir_fd=parent_fd)
    except FileNotFoundError:
        os.mkdir(name, 0o755, dir_fd=parent_fd)
        return os.open(name, flags, dir_fd=parent_fd)


def _copy_in(dir_fd: int, name: str, item: LegInput) -> None:
    try:
        out = os.open(
            name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o444, dir_fd=dir_fd
        )
    except FileExistsError:
        raise LegFileError(
            f"input {item.path} would replace a path the checkout already has"
        ) from None
    hasher = hashlib.sha256()
    try:
        with os.fdopen(out, "wb") as dst:
            src_fd = os.open(blob_path(item.sha256), os.O_RDONLY | os.O_NOFOLLOW)
            with os.fdopen(src_fd, "rb") as src:
                while chunk := src.read(_CHUNK):
                    hasher.update(chunk)
                    dst.write(chunk)
            os.fchmod(dst.fileno(), 0o444)
    except OSError as exc:
        with contextlib.suppress(OSError):
            os.unlink(name, dir_fd=dir_fd)
        raise LegFileError(
            f"input {item.path}: blob {item.sha256} could not be copied (errno {exc.errno})"
        ) from None
    if hasher.hexdigest() != item.sha256:
        with contextlib.suppress(OSError):
            os.unlink(name, dir_fd=dir_fd)
        raise LegFileError(f"input {item.path}: the stored blob no longer hashes to {item.sha256}")


def _place_one(worktree: Path, item: LegInput) -> None:
    *dirs, name = item.path.split("/")
    fd = os.open(worktree, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in dirs:
            try:
                next_fd = _open_dir(part, fd)
            except OSError as exc:
                raise LegFileError(
                    f"input {item.path}: {part!r} in the checkout is not a directory that can "
                    f"be entered without following a link (errno {exc.errno})"
                ) from None
            os.close(fd)
            fd = next_fd
        _copy_in(fd, name, item)
    finally:
        os.close(fd)


def place_inputs(worktree: Path, inputs: Sequence[LegInput]) -> None:
    """Copy each input into *worktree* at its path, mode 0444, checked against its digest.

    Every directory on the way is opened, or made and then opened, through the descriptor of
    the one above it and never through a symbolic link, so a link the checkout carries cannot
    send a file outside the tree. An input never replaces a path the checkout already has.
    Mode 0444 is a permission bit: a leg running as the host's account can change it.
    """
    if not inputs:
        return
    if os.open not in os.supports_dir_fd or os.mkdir not in os.supports_dir_fd:
        raise LegFileError("this host cannot place inputs without following links")
    for item in inputs:
        _place_one(worktree, item)
