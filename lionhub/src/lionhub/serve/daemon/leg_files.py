# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Files a leg-host leg is handed and leaves: inputs placed in its worktree, outputs kept.

A caller uploads each input once to the leg host's blob store, named by its SHA-256, and
names it in a launch by that digest and the relative path it takes in the leg's worktree.
The store sits under the host's own state, outside every worktree, and a leg's sandbox lets
it write none of it. Placing an input never follows a symbolic link the checkout carries and
never replaces a path the checkout has. A launch may also name output paths: once the leg's
process group has ended, the regular file at each is copied into the same store and named
by its digest, before the worktree is removed. See docs/guides/remote-legs.md.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import re
import secrets
import stat
import threading
import time
from collections import Counter
from collections.abc import AsyncIterator, Iterable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO, ClassVar

__all__ = (
    "BLOB_RETENTION_SECONDS",
    "MAX_INPUTS",
    "MAX_OUTPUTS",
    "MAX_TOTAL_INPUT_BYTES",
    "MAX_TOTAL_OUTPUT_BYTES",
    "SWEEP_INTERVAL_SECONDS",
    "BlobPins",
    "BlobTooLargeError",
    "LegFileError",
    "LegInput",
    "StoreFullError",
    "blob_path",
    "blob_size",
    "collect_outputs",
    "max_blob_bytes",
    "max_store_bytes",
    "open_blob",
    "parse_inputs",
    "parse_outputs",
    "pin_blobs",
    "place_inputs",
    "refresh_blob",
    "store_blob",
    "sweep_blobs",
    "sweep_blobs_if_due",
    "validate_leg_path",
)

_MAX_BLOB_BYTES_ENV = "LIONAGI_STUDIO_LEG_HOST_MAX_BLOB_BYTES"
_DEFAULT_MAX_BLOB_BYTES = 64 * 1024 * 1024
_MAX_STORE_BYTES_ENV = "LIONAGI_STUDIO_LEG_HOST_MAX_STORE_BYTES"
_DEFAULT_MAX_STORE_BYTES = 4 * 1024 * 1024 * 1024

#: The most inputs one launch may name, and the most bytes they may hold together.
MAX_INPUTS = 64
MAX_TOTAL_INPUT_BYTES = 256 * 1024 * 1024
#: The most output paths one launch may name, and the most bytes their files may hold together.
MAX_OUTPUTS = 64
MAX_TOTAL_OUTPUT_BYTES = 256 * 1024 * 1024

#: A blob no upload, presence check or launch has used for this long is removed.
BLOB_RETENTION_SECONDS = 7 * 24 * 3600
#: An upload's temporary file older than this belongs to an upload that did not finish.
_PART_RETENTION_SECONDS = 24 * 3600
#: Uploads and launches sweep the store at most once in this many seconds; see
#: :func:`sweep_blobs_if_due`.
SWEEP_INTERVAL_SECONDS = 60
_CHUNK = 1024 * 1024

_DIGEST = re.compile(r"[0-9a-f]{64}")
_COMPONENT = re.compile(r"[A-Za-z0-9._-]{1,255}")
#: A temporary file in the store: an upload's carries the digest it declares, an output's
#: carries ``out`` since its digest is known only once it is read.
_PART = re.compile(r"\.(?:[0-9a-f]{64}|out)\.[0-9a-f]{16}\.part")
_MAX_PATH_CHARS = 1024
#: Names no component of a leg path may take, compared without regard to case, since the
#: host's file system may not tell ``.GIT`` from ``.git``: git's own directory, and the
#: configuration a leg would load from its tree.
_RESERVED_NAMES = frozenset({".git", ".lionagi", ".mcp.json", ".claude"})

#: The store's temporary files being written now, each with the most bytes it may reach. The
#: store total counts each at that size, so writes running at once cannot each pass the check
#: and together take the store past it.
_in_flight: dict[str, int] = {}
#: Bytes of the files in each store that no write of this process is filling: kept blobs, and
#: temporary files that an upload or an output copy left unfinished. Counted from a listing of
#: the store the first time its room is checked, and again by each sweep; in between, each blob
#: kept adds its size, so a room check reads this total and does not list the store.
_kept: dict[Path, int] = {}
#: Held while the store total is read or moved, and while a write is entered in ``_in_flight``:
#: uploads and the sweep run on the event loop, output collection in a worker thread.
_store_lock = threading.Lock()
#: When this process last swept the store, on the monotonic clock; None before its first sweep.
_last_sweep: float | None = None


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


def open_blob(digest: str) -> tuple[BinaryIO, int] | None:
    """Stored blob *digest* opened for reading, with its size, or None when it is not held.

    The file is opened before it is read, so a sweep that removes it meanwhile cannot cut a
    read short.
    """
    try:
        fd = os.open(blob_path(digest), os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return None
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode):
        os.close(fd)
        return None
    return os.fdopen(fd, "rb"), st.st_size


class BlobPins:
    """One launch's pins on its input blobs, released once, by whichever path is first."""

    _counts: ClassVar[Counter[str]] = Counter()

    @classmethod
    def _snapshot(cls) -> Counter[str]:
        """A copy of the pin counts across all launches on this host."""
        return cls._counts.copy()

    @classmethod
    def _is_pinned(cls, digest: str) -> bool:
        return digest in cls._counts

    def __init__(self, digests: Iterable[str]) -> None:
        self._digests: tuple[str, ...] | None = tuple(digests)
        for digest in self._digests:
            self._counts[digest] += 1
            refresh_blob(digest)

    def release(self) -> None:
        """Drop these pins. Every call after the first does nothing.

        A launch that fails after its running leg has taken over its pins may release them
        on both paths; only the first counts, so neither can drop a pin another launch holds
        on the same digest.
        """
        digests, self._digests = self._digests, None
        for digest in digests or ():
            self._counts[digest] -= 1
            if self._counts[digest] <= 0:
                del self._counts[digest]


def pin_blobs(digests: Iterable[str]) -> BlobPins:
    """Keep *digests* from the sweep until the pins returned are released; mark them used now."""
    return BlobPins(digests)


def _count_store(root: Path) -> int:
    """Bytes of the blobs and temporary files in *root* that no write of this process is filling.

    Lists the whole store; call with ``_store_lock`` held.
    """
    total = 0
    for entry in root.iterdir():
        name = entry.name
        if name in _in_flight:
            continue
        if _DIGEST.fullmatch(name) or _PART.fullmatch(name):
            with contextlib.suppress(FileNotFoundError):
                total += entry.lstat().st_size
    return total


def _store_usage(root: Path) -> int:
    """Bytes the store holds or has promised; call with ``_store_lock`` held.

    Each blob, and each temporary file no write is filling, counts at its size; each write in
    progress counts at the most it may reach, however little of it has arrived. The store is
    listed only when this process has no total for it yet; after that the total is read.
    """
    kept = _kept.get(root)
    if kept is None:
        kept = _kept[root] = _count_store(root)
    return kept + sum(_in_flight.values())


@contextlib.contextmanager
def _reserved(root: Path, name: str, length: int, *, what: str) -> Iterator[None]:
    """Hold *length* bytes of the store for temporary file *name* while it is written.

    Raises StoreFullError when the store, counting every write in progress at its full
    length, has no room for *length* more.
    """
    cap = max_store_bytes()
    with _store_lock:
        if _store_usage(root) + length > cap:
            raise StoreFullError(
                f"the leg host's blob store holds at most {cap} bytes; {what} would take it "
                "past that"
            )
        _in_flight[name] = length
    try:
        yield
    finally:
        with _store_lock:
            _in_flight.pop(name, None)


class _PartWriter:
    """A temporary file of the store being filled: every byte written is also hashed."""

    def __init__(self, handle: BinaryIO) -> None:
        self._handle = handle
        self._hasher = hashlib.sha256()
        self.written = 0
        #: Set once the file is kept: True when its digest was new to the store.
        self.new = False

    def write(self, chunk: bytes) -> None:
        self._hasher.update(chunk)
        self._handle.write(chunk)
        self.written += len(chunk)

    def hexdigest(self) -> str:
        return self._hasher.hexdigest()


@contextlib.contextmanager
def _part_file(tag: str, length: int, *, what: str) -> Iterator[_PartWriter]:
    """Fill a temporary file in the store, then keep it named by the digest of what it holds.

    *length* bytes of the store are held for the file while the block runs (StoreFullError
    when there is no room). The file is created with mode 0600 and never through a link.
    When the block ends without raising, the file is closed and renamed to its digest; a
    digest the store already holds is kept as it is and marked used, and the file removed.
    When the block raises, the file is removed. No partial file ever carries a digest's name.
    """
    root = _blobs_root()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    part = root / f".{tag}.{secrets.token_hex(8)}.part"
    with _reserved(root, part.name, length, what=what):
        fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        try:
            with os.fdopen(fd, "wb") as handle:
                writer = _PartWriter(handle)
                yield writer
            digest = writer.hexdigest()
            # Under the lock, so two writes of one digest cannot both find it absent and both
            # add its size, and a sweep sees the file under one name or the other.
            with _store_lock:
                if blob_size(digest) is None:
                    os.replace(part, blob_path(digest))
                    writer.new = True
                    if root in _kept:
                        _kept[root] += writer.written
            if not writer.new:
                os.unlink(part)
                refresh_blob(digest)
        except BaseException:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(part)
            raise


def sweep_blobs(*, now: float | None = None) -> list[str]:
    """Remove blobs unused for :data:`BLOB_RETENTION_SECONDS`, and abandoned uploads.

    A blob is used when it is uploaded, checked for presence or named by a launch. A digest
    that a launch being set up or a running leg names is kept whatever its age, and so is a
    temporary file that a write of this process is still filling. Since the sweep lists the
    whole store, it also sets the store's running total to what it keeps, which takes in any
    file another process has added to the store or taken from it.

    The lock is held for the whole listing, so no blob is kept under its digest between the
    listing and the new total. The sweep runs on the event loop, at most once an interval
    (:func:`sweep_blobs_if_due`), so the wait falls only on an output being kept meanwhile in
    a worker thread.
    """
    root = _blobs_root()
    if not root.is_dir():
        # A store removed whole holds nothing: the next room check counts it afresh.
        with _store_lock:
            _kept.pop(root, None)
        return []
    now = time.time() if now is None else now
    removed = []
    kept = 0
    with _store_lock:
        for entry in sorted(root.iterdir()):
            name = entry.name
            if name in _in_flight:
                continue
            if _DIGEST.fullmatch(name):
                limit = None if BlobPins._is_pinned(name) else BLOB_RETENTION_SECONDS
            elif _PART.fullmatch(name):
                limit = _PART_RETENTION_SECONDS
            else:
                continue
            try:
                st = entry.lstat()
                if limit is not None and now - st.st_mtime > limit:
                    entry.unlink()
                    removed.append(name)
                    continue
            except FileNotFoundError:
                continue
            kept += st.st_size
        _kept[root] = kept
    return removed


def sweep_blobs_if_due() -> list[str]:
    """Sweep the store unless this process swept it less than :data:`SWEEP_INTERVAL_SECONDS` ago.

    Uploads and launches call this before they start and share one interval: the first call
    after the process starts sweeps, and a later one sweeps again only once the interval has
    passed on the monotonic clock. Blobs are kept for days and unfinished uploads for a day,
    so sweeping on every request would remove nothing more, and each sweep lists the whole
    store. A blob past its retention may stay up to one interval longer, so an upload may be
    refused for room that the next sweep frees. Returns what the sweep removed, and ``[]``
    when none was due.
    """
    global _last_sweep
    now = time.monotonic()
    with _store_lock:
        if _last_sweep is not None and now - _last_sweep < SWEEP_INTERVAL_SECONDS:
            return []
        _last_sweep = now
    return sweep_blobs()


async def store_blob(digest: str, chunks: AsyncIterator[bytes], *, length: int) -> bool:
    """Store the upload *chunks* as blob *digest*: True when it is new, False when kept.

    *length* is the size the upload declares. The body must be exactly that long and hash to
    *digest*, or nothing is stored; the size limit is enforced on the bytes as they arrive,
    not only on the declared length. A digest already stored is kept as it is, marked used,
    and its body is not read. The upload is written to a temporary file of mode 0600 in the
    store and renamed to its digest only once it checks out, so no partial blob ever carries
    a digest's name.
    """
    _check_digest(digest)
    cap = max_blob_bytes()
    if length > cap:
        raise BlobTooLargeError(f"a blob is at most {cap} bytes; this upload declares {length}")
    if blob_size(digest) is not None:
        refresh_blob(digest)
        return False
    from lionagi.ln.concurrency import run_sync

    # The declared length is held for the whole upload, so uploads running at once are
    # checked against the store together and not each against what the others have sent.
    with _part_file(digest, length, what="this upload") as part:
        async for chunk in chunks:
            # The declared length is within the cap, so stopping here also holds the bytes
            # received to the cap, whatever the body goes on to send.
            if part.written + len(chunk) > length:
                raise ValueError(f"the body is longer than its declared {length} bytes")
            if chunk:
                await run_sync(part.write, chunk)
        if part.written != length:
            raise ValueError(f"the body is {part.written} bytes, not its declared {length}")
        if part.hexdigest() != digest:
            raise ValueError(f"the body hashes to {part.hexdigest()}, not {digest}")
    return part.new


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


def parse_outputs(raw: Any) -> tuple[str, ...]:
    """A launch's ``action_outputs``, checked; raises ValueError (a 422) on the first refusal.

    Each entry is a leg path at which the leg is expected to leave a regular file. No two
    paths may be the same, or one a directory of the other, in any case.
    """
    if raw in (None, []):
        return ()
    if not isinstance(raw, list):
        raise ValueError("action_outputs must be a list of paths")
    if len(raw) > MAX_OUTPUTS:
        raise ValueError(f"action_outputs names {len(raw)} paths; a launch takes {MAX_OUTPUTS}")
    seen: dict[str, str] = {}
    for entry in raw:
        path = validate_leg_path(entry, field="action_outputs path")
        folded = path.lower()
        for other, original in seen.items():
            if _collides(folded, other):
                raise ValueError(f"action_outputs {path!r} collides with {original!r}")
        seen[folded] = path
    return tuple(seen.values())


class _OutputRefusedError(Exception):
    """An output path yields no blob; ``error`` is the word the leg's record carries."""

    def __init__(self, error: str) -> None:
        super().__init__(error)
        self.error = error


def _why_not_opened(name: str, dir_fd: int, *, final: bool) -> str:
    """Why *name* under *dir_fd* could not be opened as the next step of an output path."""
    try:
        st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return "absent"
    except OSError:
        return "unreadable"
    if stat.S_ISLNK(st.st_mode):
        return "symlink"
    if not final and not stat.S_ISDIR(st.st_mode):
        # A file where a directory of the path should be: nothing can be at the path.
        return "absent"
    if final and not stat.S_ISREG(st.st_mode):
        return "not_regular"
    return "unreadable"


def _open_output(root_fd: int, path: str) -> int:
    """Open output *path* under *root_fd* for reading, following no symbolic link on the way.

    ``O_NONBLOCK`` keeps a FIFO at the path from holding the open; it changes nothing for the
    regular file the caller then requires.
    """
    *dirs, name = path.split("/")
    fd = os.dup(root_fd)
    try:
        for part in dirs:
            try:
                next_fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            except OSError:
                raise _OutputRefusedError(_why_not_opened(part, fd, final=False)) from None
            os.close(fd)
            fd = next_fd
        try:
            return os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        except OSError:
            raise _OutputRefusedError(_why_not_opened(name, fd, final=True)) from None
    finally:
        os.close(fd)


def _store_output(fd: int, root_dev: int, budget: int) -> tuple[str, int]:
    """Copy the open output *fd* into the store; return its digest and size.

    The file must be a regular file with one link, on the worktree's own device, no larger
    than one blob may be nor than *budget*. Exactly the size it had when opened is read, so
    the cap holds while copying whatever the file does meanwhile, and a file whose size or
    modification time moved during the copy is refused rather than kept half old.
    """
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode):
        raise _OutputRefusedError("not_regular")
    if st.st_nlink != 1:
        # A second name for the file may be outside the worktree, where the leg could not
        # have read it; one link means the file is the leg's own.
        raise _OutputRefusedError("hard_linked")
    if st.st_dev != root_dev:
        raise _OutputRefusedError("other_device")
    size = st.st_size
    if size > max_blob_bytes() or size > budget:
        raise _OutputRefusedError("too_large")
    try:
        with _part_file("out", size, what="this output") as part:
            while part.written < size:
                chunk = os.read(fd, min(_CHUNK, size - part.written))
                if not chunk:
                    break
                part.write(chunk)
            after = os.fstat(fd)
            if part.written != size or after.st_size != size or after.st_mtime_ns != st.st_mtime_ns:
                raise _OutputRefusedError("changed")
    except StoreFullError:
        raise _OutputRefusedError("store_full") from None
    return part.hexdigest(), size


def collect_outputs(
    worktree: Path, paths: Sequence[str], *, group_gone: bool
) -> list[dict[str, Any]]:
    """Keep the file at each output path as a blob; one entry per path, in the order named.

    An entry is ``{"path", "sha256", "size"}`` for a file kept, or ``{"path", "error"}``
    naming why none was: ``absent``, ``symlink`` (a link on the way or at the path),
    ``not_regular``, ``hard_linked``, ``other_device``, ``too_large`` (over one blob, or over
    what the launch's outputs may hold together), ``store_full``, ``changed`` (moved while
    copied) or ``unreadable``. Nothing is read unless *group_gone* says the leg's process
    group was confirmed empty: until then every entry is ``still_running``, since a process
    of the leg could still rewrite or swap the file.
    """
    if not paths:
        return []
    if not group_gone:
        return [{"path": path, "error": "still_running"} for path in paths]
    if os.open not in os.supports_dir_fd or os.stat not in os.supports_dir_fd:
        return [{"path": path, "error": "unreadable"} for path in paths]
    try:
        root_fd = os.open(worktree, os.O_RDONLY | os.O_DIRECTORY)
    except OSError:
        return [{"path": path, "error": "unreadable"} for path in paths]
    results: list[dict[str, Any]] = []
    budget = MAX_TOTAL_OUTPUT_BYTES
    try:
        root_dev = os.fstat(root_fd).st_dev
        for path in paths:
            try:
                fd = _open_output(root_fd, path)
                try:
                    digest, size = _store_output(fd, root_dev, budget)
                finally:
                    os.close(fd)
            except _OutputRefusedError as exc:
                results.append({"path": path, "error": exc.error})
                continue
            except OSError:
                results.append({"path": path, "error": "unreadable"})
                continue
            budget -= size
            results.append({"path": path, "sha256": digest, "size": size})
    finally:
        os.close(root_fd)
    return results
