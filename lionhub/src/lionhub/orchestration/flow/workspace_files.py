# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""The files a version 2 written graph's run moves (ADR-0069 Amendment 6 H6).

A flow node's ``seed`` is listed once at submit (:func:`list_seed`) and copied into each of
its item workspaces when the workspace is made (:func:`copy_seed`), every file checked against
that listing. After a node ends, the regular files of its output directory are copied into the
run's artifact store (:func:`collect_artifacts`). An operation's artifact directory is digested
when the operation completes (:func:`artifact_dir_digest`), so a resume can tell whether it
changed since. A file is opened without following a link and without blocking, checked on its open descriptor (a regular file with one link) and read from
that descriptor, so a link or a special file put in place of a listed file is never read.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import secrets
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from lionhub.orchestration.flow.command import make_private_dirs

__all__ = (
    "ARTIFACT_STORE_DIRNAME",
    "MAX_ARTIFACT_BYTES",
    "MAX_ARTIFACT_FILES",
    "MAX_SEED_BYTES",
    "MAX_SEED_FILES",
    "SEED_LISTINGS_DIRNAME",
    "Collection",
    "WorkspaceFileError",
    "artifact_dir_digest",
    "collect_artifacts",
    "copy_seed",
    "file_digest",
    "list_seed",
    "open_replacing",
    "read_seed_listing",
    "replace_file",
    "replace_file_in",
    "seed_listing_record",
    "valid_artifact_records",
    "valid_seed_listing",
    "valid_seed_record",
    "write_seed_listing",
)

# What one seed may hold (H6, H10 group 10).
MAX_SEED_FILES = 16_384
MAX_SEED_BYTES = 1024**3
# What one item's nodes, or one node outside any item, may leave as artifacts (H6).
MAX_ARTIFACT_FILES = 1024
MAX_ARTIFACT_BYTES = 256 * 1024**2
# The directory of a run's state root that holds its artifacts, out of every child's reach.
ARTIFACT_STORE_DIRNAME = "artifact-store"
# The directory of a run's state root that keeps each seed listing, named by its sha256.
SEED_LISTINGS_DIRNAME = "seed-listings"

_CHUNK = 1024 * 1024
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | _NOFOLLOW
# Without blocking, so a FIFO is opened and then refused rather than waited on.
_FILE_FLAGS = os.O_RDONLY | os.O_NONBLOCK | _NOFOLLOW
_CREATE_FLAGS = os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW
_ARTIFACT_KEYS = frozenset({"name", "path", "size", "sha256", "node"})
_HEX = frozenset("0123456789abcdef")


class WorkspaceFileError(ValueError):
    """A seed holds what a run does not copy, or changed since it was listed.

    ``rule`` names why: ``seed``, ``seed-entry`` or ``seed-too-large`` when it is listed,
    ``seed-listing`` when the run directory's copy of its listing is not the one recorded,
    ``seed.changed`` when it is copied.
    """

    def __init__(self, rule: str, message: str) -> None:
        super().__init__(message)
        self.rule = rule


@dataclass(frozen=True)
class Collection:
    """What :func:`collect_artifacts` copied, in name order, and why it stopped, if it did.

    ``reason`` is None when every file was collected, ``artifact.collection`` when the
    output directory held something that is not collected, and ``artifact.limit`` when the
    files would pass the limits; ``message`` says which. Each artifact is
    ``{"name", "path", "size", "sha256", "node"}``: its name in the output directory, where
    the store holds it, its size and sha256, and the node that made it.
    """

    artifacts: tuple[dict[str, Any], ...] = ()
    reason: str | None = None
    message: str | None = None


class _RefusedError(Exception):
    """An entry that is not a regular file with one link, and what it is instead."""

    def __init__(self, what: str) -> None:
        super().__init__(what)
        self.what = what


def _kind(info: os.stat_result) -> str:
    mode = info.st_mode
    if stat.S_ISLNK(mode):
        return "a symbolic link"
    if stat.S_ISDIR(mode):
        return "a directory"
    if stat.S_ISFIFO(mode):
        return "a FIFO"
    if stat.S_ISSOCK(mode):
        return "a socket"
    if stat.S_ISCHR(mode) or stat.S_ISBLK(mode):
        return "a device"
    if stat.S_ISREG(mode):
        return f"a regular file with {info.st_nlink} links"
    return "neither a directory nor a regular file"


def _open_regular(dir_fd: int, name: str) -> tuple[int, os.stat_result]:
    """*name* in the directory *dir_fd*, opened without following a link and without
    blocking, and checked on its descriptor: a regular file with one link."""
    try:
        fd = os.open(name, _FILE_FLAGS, dir_fd=dir_fd)
    except OSError as exc:
        try:
            info = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
        except OSError:
            raise _RefusedError(f"unreadable: {exc.strerror}") from None
        if stat.S_ISREG(info.st_mode):
            raise _RefusedError(f"unreadable: {exc.strerror}") from None
        raise _RefusedError(_kind(info)) from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise _RefusedError(_kind(info))
    except BaseException:
        os.close(fd)
        raise
    return fd, info


def _copy_fd(source: int, target: int | None, *, limit: int) -> tuple[int, str]:
    """Read *source* to its end, or past *limit* bytes, hashing what it reads and writing it
    to *target* when one is given; return how many bytes were read and their sha256."""
    digest = hashlib.sha256()
    total = 0
    while total <= limit:
        chunk = os.read(source, min(_CHUNK, limit + 1 - total))
        if not chunk:
            break
        total += len(chunk)
        digest.update(chunk)
        if target is not None:
            view = memoryview(chunk)
            while view:
                view = view[os.write(target, view) :]
    return total, digest.hexdigest()


def list_seed(seed: str) -> dict[str, Any]:
    """The listing of the seed directory *seed* (ADR-0069 Amendment 6 H6).

    Returns ``{"path", "bytes", "dirs", "files"}``: the seed as given, its total size, its
    directories, and each file as ``{"path", "size", "sha256"}``, every path relative to
    the seed, a directory before what it holds and names in sorted order. The walk follows no
    link: *seed* itself and each directory below it are opened without following one, and
    each file is read through its own descriptor.

    Raises:
        WorkspaceFileError: ``seed`` when *seed* is not a directory that opens without
            following a link; ``seed-entry`` when it holds anything but directories and
            regular files with one link, or a file changed while it was read;
            ``seed-too-large`` past :data:`MAX_SEED_FILES` files or :data:`MAX_SEED_BYTES`.
    """
    try:
        root = os.open(seed, _DIR_FLAGS)
    except OSError as exc:
        raise WorkspaceFileError(
            "seed",
            f"the seed {seed!r} is not a directory that opens without following a link: "
            f"{exc.strerror}",
        ) from None
    listing: dict[str, Any] = {"path": seed, "bytes": 0, "dirs": [], "files": []}
    try:
        _walk_seed(root, "", listing)
    finally:
        os.close(root)
    return listing


def _walk_seed(fd: int, prefix: str, listing: dict[str, Any]) -> None:
    seed = listing["path"]
    for name in sorted(os.listdir(fd)):
        rel = f"{prefix}{name}"
        info = os.stat(name, dir_fd=fd, follow_symlinks=False)
        if stat.S_ISDIR(info.st_mode):
            listing["dirs"].append(rel)
            child = os.open(name, _DIR_FLAGS, dir_fd=fd)
            try:
                _walk_seed(child, f"{rel}/", listing)
            finally:
                os.close(child)
            continue
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise WorkspaceFileError(
                "seed-entry",
                f"the seed {seed!r} holds {rel!r}, which is {_kind(info)}; a seed holds only "
                "directories and regular files with one link",
            )
        if len(listing["files"]) == MAX_SEED_FILES:
            raise WorkspaceFileError(
                "seed-too-large", f"the seed {seed!r} holds more than {MAX_SEED_FILES} files"
            )
        if listing["bytes"] + info.st_size > MAX_SEED_BYTES:
            raise WorkspaceFileError(
                "seed-too-large", f"the seed {seed!r} holds more than {MAX_SEED_BYTES} bytes"
            )
        try:
            file_fd, opened = _open_regular(fd, name)
        except _RefusedError as refused:
            raise WorkspaceFileError(
                "seed-entry",
                f"the seed {seed!r} holds {rel!r}, which is {refused.what}; a seed holds "
                "only directories and regular files with one link",
            ) from None
        try:
            size, sha256 = _copy_fd(file_fd, None, limit=info.st_size)
        finally:
            os.close(file_fd)
        if (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino) or size != info.st_size:
            raise WorkspaceFileError(
                "seed-entry", f"the seed {seed!r}: {rel!r} changed while it was listed"
            )
        listing["bytes"] += size
        listing["files"].append({"path": rel, "size": size, "sha256": sha256})


def artifact_dir_digest(path: str | os.PathLike[str], *, skip: str | None = None) -> str:
    """The sha256 a flow's checkpoint records of an operation's artifact directory *path*.

    It is taken over a listing of everything below *path*, names in sorted order and a
    directory before what it holds: each directory, each regular file by its size and the
    sha256 of its bytes, each symbolic link by its target, and anything else by its kind. The
    walk follows no link, and each file is read through its own descriptor in chunks, so
    memory stays flat however large the directory is. A top-level entry named *skip* is left
    out. A missing *path* lists as an empty directory. A *path* that does not open as a
    directory without following a link, and an entry that cannot be read, are listed by what
    they are or why they could not be read, so nothing here raises and a change to the
    directory changes the digest.
    """
    digest = hashlib.sha256()

    def add(*fields: Any) -> None:
        digest.update(json.dumps(fields, separators=(",", ":")).encode())
        digest.update(b"\n")

    try:
        root = os.open(path, _DIR_FLAGS)
    except FileNotFoundError:
        return digest.hexdigest()
    except OSError as exc:
        try:
            what = _kind(os.lstat(path))
        except OSError:
            what = f"unreadable: {exc.strerror}"
        add("root", what)
        return digest.hexdigest()
    try:
        _walk_digest(root, "", skip, add)
    finally:
        os.close(root)
    return digest.hexdigest()


def _walk_digest(fd: int, prefix: str, skip: str | None, add: Any) -> None:
    try:
        names = sorted(os.listdir(fd))
    except OSError as exc:
        add("unlistable", prefix, exc.strerror)
        return
    for name in names:
        if not prefix and name == skip:
            continue
        rel = f"{prefix}{name}"
        try:
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
        except OSError as exc:
            add("unreadable", rel, exc.strerror)
            continue
        if stat.S_ISDIR(info.st_mode):
            add("dir", rel)
            try:
                child = os.open(name, _DIR_FLAGS, dir_fd=fd)
            except OSError as exc:
                add("unreadable", rel, exc.strerror)
                continue
            try:
                _walk_digest(child, f"{rel}/", None, add)
            finally:
                os.close(child)
        elif stat.S_ISLNK(info.st_mode):
            try:
                add("link", rel, os.readlink(name, dir_fd=fd))
            except OSError as exc:
                add("unreadable", rel, exc.strerror)
        elif stat.S_ISREG(info.st_mode):
            add("file", rel, *_file_fields(fd, name))
        else:
            add("other", rel, _kind(info))


def _file_fields(dir_fd: int, name: str) -> tuple[Any, ...]:
    """The size and sha256 of the regular file *name* in *dir_fd*, read through its own
    descriptor in chunks, or what it turned out to be or why it could not be read."""
    try:
        fd = os.open(name, _FILE_FLAGS, dir_fd=dir_fd)
    except OSError as exc:
        return ("unreadable", exc.strerror)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            return ("not a regular file", _kind(info))
        digest = hashlib.sha256()
        size = 0
        while chunk := os.read(fd, _CHUNK):
            size += len(chunk)
            digest.update(chunk)
        return (size, digest.hexdigest())
    except OSError as exc:
        return ("unreadable", exc.strerror)
    finally:
        os.close(fd)


def file_digest(directory: str | os.PathLike[str], name: str) -> str | None:
    """The sha256 of the regular file *name* in *directory*, or None when there is none.

    Neither *directory* nor the file is opened through a link. Something under *name* that
    is not a regular file, or a file that cannot be read, gives a sentence saying so, which
    no sha256 equals.
    """
    try:
        dir_fd = os.open(directory, _DIR_FLAGS)
    except OSError:
        return None
    try:
        try:
            info = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
        except FileNotFoundError:
            return None
        except OSError as exc:
            return f"unreadable: {exc.strerror}"
        if not stat.S_ISREG(info.st_mode):
            return _kind(info)
        fields = _file_fields(dir_fd, name)
    finally:
        os.close(dir_fd)
    return fields[1] if isinstance(fields[0], int) else f"{fields[0]}: {fields[1]}"


def _safe_relative(path: Any) -> bool:
    """Whether *path* names something below a directory: no empty, ``.`` or ``..`` part."""
    return isinstance(path, str) and all(part not in ("", ".", "..") for part in path.split("/"))


def valid_seed_listing(record: Any) -> bool:
    """Whether *record* has the shape :func:`list_seed` gives, every path in it below the
    seed, as a plan entry must before a resume copies from it."""
    if not (
        isinstance(record, dict)
        and set(record) == {"path", "bytes", "dirs", "files"}
        and isinstance(record["path"], str)
        and os.path.isabs(record["path"])
        and type(record["bytes"]) is int
        and isinstance(record["dirs"], list)
        and all(_safe_relative(each) for each in record["dirs"])
        and isinstance(record["files"], list)
    ):
        return False
    return all(
        isinstance(entry, dict)
        and set(entry) == {"path", "size", "sha256"}
        and _safe_relative(entry["path"])
        and type(entry["size"]) is int
        and isinstance(entry["sha256"], str)
        and len(entry["sha256"]) == 64
        and set(entry["sha256"]) <= _HEX
        for entry in record["files"]
    )


def _seed_listing_bytes(listing: Mapping[str, Any]) -> bytes:
    """The bytes a run keeps of a seed *listing*: its JSON, keys sorted, without spaces."""
    return json.dumps(listing, sort_keys=True, separators=(",", ":")).encode()


def seed_listing_record(listing: Mapping[str, Any]) -> dict[str, str]:
    """What a flow node's plan entry carries of its seed *listing* (H6): the seed's path and
    the sha256 of the listing's bytes, the name the run directory keeps the listing under
    (:func:`write_seed_listing`)."""
    digest = hashlib.sha256(_seed_listing_bytes(listing)).hexdigest()
    return {"path": listing["path"], "sha256": digest}


def valid_seed_record(record: Any) -> bool:
    """Whether *record* has the shape :func:`seed_listing_record` gives."""
    return (
        isinstance(record, dict)
        and set(record) == {"path", "sha256"}
        and isinstance(record["path"], str)
        and os.path.isabs(record["path"])
        and isinstance(record["sha256"], str)
        and len(record["sha256"]) == 64
        and set(record["sha256"]) <= _HEX
    )


def _read_listing(dir_fd: int, name: str, where: Path) -> bytes:
    """The bytes of the listing *name* in the directory *dir_fd* (which is *where*), read
    through a descriptor checked to be a regular file with one link."""
    try:
        fd, _ = _open_regular(dir_fd, name)
    except _RefusedError as refused:
        raise WorkspaceFileError(
            "seed-listing",
            f"the seed listing {str(where / name)!r} cannot be read: {refused.what}",
        ) from None
    chunks: list[bytes] = []
    try:
        while chunk := os.read(fd, _CHUNK):
            chunks.append(chunk)
    finally:
        os.close(fd)
    return b"".join(chunks)


def write_seed_listing(directory: str | os.PathLike[str], listing: Mapping[str, Any]) -> Path:
    """Keep the seed *listing* in the run directory *directory* as
    ``seed-listings/<sha256>.json``, named by the digest :func:`seed_listing_record` gives
    (H6), so a checkpoint carries the digest and never the listing.

    The file is created owner-only and exclusively, without following a link. One already
    there holding the same bytes (two flow nodes with one seed, or the same run's directory
    written twice) is kept. Returns the file's path.

    Raises:
        WorkspaceFileError: ``seed-listing`` when a file of that name holds other bytes or
            is not a regular file with one link.
        OSError: when the directory or the file cannot be made or written.
    """
    data = _seed_listing_bytes(listing)
    where = Path(directory) / SEED_LISTINGS_DIRNAME
    name = f"{hashlib.sha256(data).hexdigest()}.json"
    with contextlib.suppress(FileExistsError):
        os.mkdir(where, 0o700)
    dir_fd = os.open(where, _DIR_FLAGS)
    try:
        try:
            fd = os.open(name, _CREATE_FLAGS, 0o600, dir_fd=dir_fd)
        except FileExistsError:
            if _read_listing(dir_fd, name, where) == data:
                return where / name
            raise WorkspaceFileError(
                "seed-listing",
                f"{str(where / name)!r} already exists and does not hold this seed listing",
            ) from None
        try:
            view = memoryview(data)
            while view:
                view = view[os.write(fd, view) :]
        finally:
            os.close(fd)
    finally:
        os.close(dir_fd)
    return where / name


def read_seed_listing(directory: str | os.PathLike[str], record: Mapping[str, Any]) -> Any:
    """The seed listing a plan entry's *record* names, read from the run directory
    *directory* (H6): ``seed-listings/<sha256>.json``, opened without following a link and
    checked against the record's sha256, the shape :func:`list_seed` gives and the record's
    path.

    Raises:
        WorkspaceFileError: ``seed-listing`` when the file is missing, is not a regular file
            with one link, or holds anything but the listing the record names.
    """
    where = Path(directory) / SEED_LISTINGS_DIRNAME
    name = f"{record['sha256']}.json"
    try:
        dir_fd = os.open(where, _DIR_FLAGS)
    except OSError as exc:
        raise WorkspaceFileError(
            "seed-listing",
            f"the run's seed listings {str(where)!r} cannot be opened: {exc.strerror}",
        ) from None
    try:
        data = _read_listing(dir_fd, name, where)
    finally:
        os.close(dir_fd)
    if hashlib.sha256(data).hexdigest() != record["sha256"]:
        raise WorkspaceFileError(
            "seed-listing",
            f"the seed listing {str(where / name)!r} does not match the digest its plan "
            "entry recorded",
        )
    try:
        listing = json.loads(data)
    except ValueError:
        listing = None
    if not valid_seed_listing(listing) or listing["path"] != record["path"]:
        raise WorkspaceFileError(
            "seed-listing",
            f"the seed listing {str(where / name)!r} is not a listing of the seed "
            f"{record['path']!r}",
        )
    return listing


def copy_seed(listing: Mapping[str, Any], workspace: Path) -> None:
    """Copy the seed *listing* names into the new, empty item *workspace* (H6).

    Each listed directory is made owner-only, then each listed file is read from the seed
    through a descriptor opened one path part at a time without following a link, checked on
    that descriptor (a regular file with one link) and against the listing's size and
    sha256, and written to a file created in the workspace with the owner's permission bits.
    Only listed files are copied, so a file added to the seed since it was listed is not.

    Raises:
        WorkspaceFileError: ``seed.changed``, naming the first file that is no longer the
            one listed or cannot be read; what was copied before it stays.
    """
    seed = listing["path"]
    try:
        root = os.open(seed, _DIR_FLAGS)
    except OSError as exc:
        raise WorkspaceFileError(
            "seed.changed",
            f"the seed {seed!r} no longer opens as a directory without following a link: "
            f"{exc.strerror}",
        ) from None
    try:
        target = os.open(workspace, _DIR_FLAGS)
        try:
            for rel in listing["dirs"]:
                os.mkdir(rel, 0o700, dir_fd=target)
            for entry in listing["files"]:
                _copy_seed_file(root, target, entry, seed)
        finally:
            os.close(target)
    finally:
        os.close(root)


def _copy_seed_file(root: int, target: int, entry: Mapping[str, Any], seed: str) -> None:
    rel = entry["path"]
    *parents, name = rel.split("/")
    opened: list[int] = []
    try:
        fd = root
        for part in parents:
            fd = os.open(part, _DIR_FLAGS, dir_fd=fd)
            opened.append(fd)
        source, info = _open_regular(fd, name)
    except (OSError, _RefusedError) as exc:
        what = exc.what if isinstance(exc, _RefusedError) else exc.strerror
        raise WorkspaceFileError(
            "seed.changed",
            f"the seed {seed!r}: {rel!r} is no longer the file listed at submit ({what})",
        ) from None
    finally:
        for each in opened:
            os.close(each)
    try:
        copy = os.open(rel, _CREATE_FLAGS, (info.st_mode & 0o700) | 0o600, dir_fd=target)
        try:
            size, sha256 = _copy_fd(source, copy, limit=entry["size"])
        finally:
            os.close(copy)
    finally:
        os.close(source)
    if size != entry["size"] or sha256 != entry["sha256"]:
        raise WorkspaceFileError(
            "seed.changed", f"the seed {seed!r}: {rel!r} differs from the file listed at submit"
        )


def collect_artifacts(
    output_dir: Path,
    state_root: Path,
    *,
    node: str,
    execution: int,
    owner: str,
    used_files: int = 0,
    used_bytes: int = 0,
    skip: str | None = None,
) -> Collection:
    """Copy each regular file of the node *node*'s *output_dir* into the run's artifact
    store (ADR-0069 Amendment 6 H6).

    The store keeps execution *execution* of the node at
    ``<state_root>/artifact-store/<node id, one directory per segment>/<execution>``, each
    directory owner-only and each file created there exclusively, owner-only. Collection is
    flat and in name order: the first entry that is not a regular file with one link (a
    subdirectory, a link, a device, a FIFO, a socket, a file with more than one link) stops
    it with ``artifact.collection``. *owner* names what the limits count for, the node's item
    or the node itself, in a message; *used_files* and *used_bytes* are what that item's other
    nodes already left, and a file that would take the total past :data:`MAX_ARTIFACT_FILES`
    files or :data:`MAX_ARTIFACT_BYTES` stops it with ``artifact.limit``. What was copied
    before a stop is returned with it. A missing output directory holds no artifact. An entry
    named *skip* is checked like any other and then left out: that file is the run's, not the
    node's.
    """
    try:
        source = os.open(output_dir, _DIR_FLAGS)
    except FileNotFoundError:
        return Collection()
    except OSError as exc:
        return Collection(
            reason="artifact.collection",
            message=f"the output directory {output_dir} does not open as a directory without "
            f"following a link: {exc.strerror}",
        )
    artifacts: list[dict[str, Any]] = []
    files, total = used_files, used_bytes
    store: Path | None = None
    try:
        for name in sorted(os.listdir(source)):
            try:
                fd, info = _open_regular(source, name)
            except _RefusedError as refused:
                return Collection(
                    tuple(artifacts),
                    "artifact.collection",
                    f"the output directory {output_dir} holds {name!r}, which is "
                    f"{refused.what}; only regular files with one link are collected",
                )
            if name == skip:
                os.close(fd)
                continue
            try:
                if files + 1 > MAX_ARTIFACT_FILES:
                    return Collection(
                        tuple(artifacts),
                        "artifact.limit",
                        f"{owner} would leave more than {MAX_ARTIFACT_FILES} artifact files; "
                        "the list is incomplete",
                    )
                if total + info.st_size > MAX_ARTIFACT_BYTES:
                    return Collection(
                        tuple(artifacts),
                        "artifact.limit",
                        f"{owner} would leave more than {MAX_ARTIFACT_BYTES} bytes of "
                        "artifacts; the list is incomplete",
                    )
                if store is None:
                    store = make_private_dirs(
                        state_root, [ARTIFACT_STORE_DIRNAME, *node.split("/"), str(execution)]
                    )
                path = store / name
                copy = os.open(path, _CREATE_FLAGS, 0o600)
                try:
                    try:
                        size, sha256 = _copy_fd(fd, copy, limit=info.st_size)
                    finally:
                        os.close(copy)
                except OSError:
                    # A copy cut short is no artifact: the store keeps only what is listed.
                    os.unlink(path)
                    raise
            finally:
                os.close(fd)
            if size != info.st_size:
                # The file changed while it was read: its copy is no artifact either.
                os.unlink(path)
                return Collection(
                    tuple(artifacts),
                    "artifact.collection",
                    f"the output directory {output_dir}: {name!r} changed while it was collected",
                )
            files += 1
            total += size
            artifacts.append(
                {"name": name, "path": str(path), "size": size, "sha256": sha256, "node": node}
            )
    except OSError as exc:
        return Collection(
            tuple(artifacts),
            "artifact.collection",
            f"the output directory {output_dir} could not be collected: {exc.strerror or exc}",
        )
    finally:
        os.close(source)
    return Collection(tuple(artifacts))


def _create_in(dir_fd: int, name: str, data: bytes) -> int:
    """Create a file holding *data* in the directory open as *dir_fd*, rename it over
    *name* and return it open for writing.

    The file is created under a fresh name, exclusively, owner-only and without following a
    link, and *data* is written to it before the rename. Whatever stood under the name (a
    file, a link, a FIFO) is replaced without being opened, so nothing is written through
    it. An OSError leaves no temporary file behind.
    """
    temporary = f".{name}.{secrets.token_hex(8)}.tmp"
    fd = os.open(temporary, _CREATE_FLAGS, 0o600, dir_fd=dir_fd)
    try:
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view) :]
        # rename, not replace: of the two only rename takes a directory descriptor on
        # every POSIX platform, and it replaces an existing name all the same.
        os.rename(temporary, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
    except BaseException:
        os.close(fd)
        try:
            os.unlink(temporary, dir_fd=dir_fd)
        except OSError:
            pass
        raise
    return fd


def _create_over(path: Path, data: bytes) -> int:
    """As :func:`_create_in`, in *path*'s directory, opened without following a link."""
    dir_fd = os.open(path.parent, _DIR_FLAGS)
    try:
        return _create_in(dir_fd, path.name, data)
    finally:
        os.close(dir_fd)


def replace_file(path: Path, data: bytes) -> None:
    """Put *data* at *path* by renaming a new owner-only file over it.

    For a file the run writes into a directory a node can write: a link or a FIFO the node
    left under the name is replaced, never written through or opened, and a reader sees the
    old file or the whole new one. Raises OSError, with no temporary file left behind.
    """
    os.close(_create_over(path, data))


def replace_file_in(dir_fd: int, name: str, data: bytes) -> None:
    """As :func:`replace_file`, for the file *name* in the directory open as *dir_fd*.

    For a directory reached by descriptor, as ``open_private_dirs`` opens one, so no step of
    its path is looked up again when the file is written.
    """
    os.close(_create_in(dir_fd, name, data))


def open_replacing(path: Path) -> int:
    """A new, empty, owner-only file renamed over *path*, returned open for writing.

    As :func:`replace_file`, for a file written as it goes, such as a log.
    """
    return _create_over(path, b"")


def valid_artifact_records(records: Any) -> bool:
    """Whether *records* is a list of artifacts as :class:`Collection` holds them."""
    return isinstance(records, list) and all(
        isinstance(each, dict)
        and set(each) == _ARTIFACT_KEYS
        and isinstance(each["name"], str)
        and isinstance(each["path"], str)
        and isinstance(each["node"], str)
        and type(each["size"]) is int
        and isinstance(each["sha256"], str)
        for each in records
    )
