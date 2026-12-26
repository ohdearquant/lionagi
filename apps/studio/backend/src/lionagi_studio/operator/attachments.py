# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Conversation-owned Studio image storage, independent of turn delivery."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import stat
import time
import uuid
from collections.abc import AsyncIterable, AsyncIterator, Callable, Iterator
from contextlib import closing, contextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from itertools import islice
from pathlib import Path

from aiosqlite import Connection, Row

from lionagi.ln.concurrency import CancelScope, run_sync
from lionagi.ln.concurrency.errors import shield_quietly
from lionhub.orchestration.state_store import open_db

from ..config import OperatorAttachmentLimits
from ._image_upload import StagedImage, stage_image
from .store import (
    OperatorNotFoundError,
    OperatorStore,
    OperatorStoreError,
    OperatorValidationError,
)
from .types import OperatorAttachment

_log = logging.getLogger("lionagi.studio.operator.attachments")

_ATTACHMENT_MISSING = "Operator attachment not found."
_SWEEP_BATCH = 100
_UNCLAIMED_MAX_AGE = 24 * 60 * 60


@contextmanager
def _directory(root: Path, conversation_id: str, *, create: bool = False) -> Iterator[int]:
    if not hasattr(os, "O_NOFOLLOW") or not hasattr(os, "O_DIRECTORY"):
        raise OSError("No-follow attachment storage is unavailable")
    try:
        canonical_id = str(uuid.UUID(conversation_id))
    except ValueError as exc:
        raise FileNotFoundError from exc
    if conversation_id != canonical_id:
        raise FileNotFoundError
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    if create:
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
    root_fd = os.open(root, flags)
    try:
        if create:
            with suppress(FileExistsError):
                os.mkdir(conversation_id, mode=0o700, dir_fd=root_fd)
        fd = os.open(conversation_id, flags, dir_fd=root_fd)
        try:
            yield fd
        finally:
            os.close(fd)
    finally:
        os.close(root_fd)


def _locate(row: Row) -> tuple[str, str]:
    conversation_id, attachment_id = row["conversation_id"], row["id"]
    try:
        canonical_id = uuid.UUID(attachment_id).hex
    except ValueError as exc:
        raise FileNotFoundError from exc
    if (
        attachment_id != canonical_id
        or row["relative_path"] != f"{conversation_id}/{attachment_id}"
    ):
        raise FileNotFoundError
    return conversation_id, attachment_id


async def _attachment_row(db: Connection, conversation_id: str, attachment_id: str) -> Row:
    row = await (
        await db.execute(
            "SELECT a.* FROM studio_operator_attachments a "
            "JOIN studio_operator_conversations c ON c.id = a.conversation_id "
            "WHERE c.status != 'deleted' AND a.conversation_id = ? AND a.id = ?",
            (conversation_id, attachment_id),
        )
    ).fetchone()
    if row is None:
        raise OperatorNotFoundError(_ATTACHMENT_MISSING)
    return row


def _refuse_over_limits(
    count: int, conversation_bytes: int, root_bytes: int, limits: OperatorAttachmentLimits
) -> None:
    """Refuse when *count* attachments already fill the conversation, or when the byte totals,
    each including the upload being judged, exceed the conversation or storage limit."""
    if count >= limits.max_conversation_count:
        raise OperatorValidationError(
            "This conversation has reached its attachment count limit.",
            details={"reason": "attachment_count_exceeded"},
        )
    if conversation_bytes > limits.max_conversation_bytes:
        raise OperatorValidationError(
            "This conversation has reached its attachment byte limit.",
            details={"reason": "attachment_conversation_bytes_exceeded"},
        )
    if root_bytes > limits.max_root_bytes:
        raise OperatorValidationError(
            "Studio Operator attachments have reached their total storage limit.",
            details={"reason": "attachment_storage_full"},
        )


async def _stored_totals(db: Connection, conversation_id: str) -> tuple[int, int, int]:
    """The registered attachments' count and bytes in the conversation, and bytes in all."""
    count, size_in_conversation = await (
        await db.execute(
            "SELECT COUNT(*), COALESCE(SUM(byte_count), 0) FROM studio_operator_attachments "
            "WHERE conversation_id = ?",
            (conversation_id,),
        )
    ).fetchone()
    (stored_bytes,) = await (
        await db.execute("SELECT COALESCE(SUM(byte_count), 0) FROM studio_operator_attachments")
    ).fetchone()
    return count, size_in_conversation, stored_bytes


async def _check_limits(
    db: Connection, conversation_id: str, size: int, limits: OperatorAttachmentLimits
) -> None:
    count, size_in_conversation, stored_bytes = await _stored_totals(db, conversation_id)
    _refuse_over_limits(count, size_in_conversation + size, stored_bytes + size, limits)


@dataclass(eq=False, slots=True)
class _Staging:
    """An upload in flight: the bytes it has staged, and what registered since it joined."""

    conversation_id: str
    byte_count: int = 0
    # Set once the whole body is staged and the upload is registering it.
    registering: bool = False
    # Registered by other uploads after this one joined, so possibly absent from the stored
    # totals it read.
    registered_bytes: int = 0
    registered_in_conversation: int = 0
    registered_uploads_in_conversation: int = 0


# The uploads in flight into each Operator database, keyed by its path, oldest first. The limits
# count registered rows only, so an upload's body is counted here from the moment it joins until
# it registers or fails, and its bytes then count for every upload still in flight through
# ``registered_bytes``. An upload is charged for what is stored, what registered since it
# joined, its own bytes, every older upload's bytes, and any upload that is registering. It is
# never charged for a newer upload that is still staging, so of two uploads that each fit while
# both are staging, the newer one is the one refused. The registration's own check inside the
# writer transaction stays the final word.
#
# This count lives in one process. Uploads staging in another server process on the same
# database are not in it, so across processes only the registration check limits them: each may
# stage a body that fits on its own, and the one that registers second is refused after its
# bytes have arrived.
_STAGING: dict[str, list[_Staging]] = {}


def _in_flight(staging: _Staging, uploads: list[_Staging]) -> tuple[int, int, int]:
    """What *staging* is charged for beyond the stored totals it read.

    Returns the bytes in its conversation, the bytes in all conversations, and the number of
    other uploads in its conversation.
    """
    position = uploads.index(staging)
    charged = [u for i, u in enumerate(uploads) if i <= position or u.registering]
    own = [u for u in charged if u.conversation_id == staging.conversation_id]
    return (
        staging.registered_in_conversation + sum(u.byte_count for u in own),
        staging.registered_bytes + sum(u.byte_count for u in charged),
        staging.registered_uploads_in_conversation + len(own) - 1,
    )


def _record_registration(staging: _Staging, uploads: list[_Staging]) -> None:
    """Count a registered upload's bytes for every other upload still in flight."""
    for other in uploads:
        if other is staging:
            continue
        other.registered_bytes += staging.byte_count
        if other.conversation_id == staging.conversation_id:
            other.registered_in_conversation += staging.byte_count
            other.registered_uploads_in_conversation += 1


async def _counted(
    chunks: AsyncIterable[bytes],
    staging: _Staging,
    uploads: list[_Staging],
    conversation_bytes: int,
    root_bytes: int,
    limits: OperatorAttachmentLimits,
) -> AsyncIterator[bytes]:
    """Pass *chunks* through, refusing as soon as the staged bytes would exceed a byte limit."""
    async for chunk in chunks:
        staging.byte_count += len(chunk)
        in_conversation, in_all, _ = _in_flight(staging, uploads)
        _refuse_over_limits(0, conversation_bytes + in_conversation, root_bytes + in_all, limits)
        yield chunk


class OperatorAttachments:
    def __init__(self, store: OperatorStore, root: Path) -> None:
        self.store = store
        self.root = root

    async def upload(
        self, conversation_id: str, chunks: AsyncIterable[bytes]
    ) -> OperatorAttachment:
        try:
            conversation_id = (await self.store.get_conversation(conversation_id))["id"]
            limits = _configured_limits()
            key = str(self.store.path())
            staging = _Staging(conversation_id)
            uploads = _STAGING.setdefault(key, [])
            # Joined before the stored totals are read, so an upload that registers after the
            # read is counted through this one's registered totals. One that registers during
            # the read can be counted twice, which can only refuse early, never admit too much.
            uploads.append(staging)
            try:
                # Refuse a caller already at a limit before any of the body is read or written.
                async with open_db(key) as db:
                    count, conversation_bytes, root_bytes = await _stored_totals(
                        db, conversation_id
                    )
                in_conversation, in_all, others = _in_flight(staging, uploads)
                _refuse_over_limits(
                    count + others,
                    conversation_bytes + in_conversation + 1,
                    root_bytes + in_all + 1,
                    limits,
                )
                body = _counted(chunks, staging, uploads, conversation_bytes, root_bytes, limits)
                with _directory(self.root, conversation_id, create=True) as directory:
                    async with stage_image(body, directory, limits) as image:
                        staging.registering = True
                        attachment = await self._register(conversation_id, directory, image, limits)
                # No await between this and the removal below, so no upload in flight sees
                # these bytes counted twice or not at all.
                _record_registration(staging, uploads)
                return attachment
            finally:
                uploads.remove(staging)
                if not uploads and _STAGING.get(key) is uploads:
                    del _STAGING[key]
        except OperatorNotFoundError as exc:
            raise OperatorNotFoundError(_ATTACHMENT_MISSING) from exc
        except FileNotFoundError as exc:
            raise OperatorNotFoundError(_ATTACHMENT_MISSING) from exc
        except (OSError, ValueError) as exc:
            _log.warning("Could not store an Operator attachment.", exc_info=exc)
            raise OperatorStoreError("Could not store the Operator attachment.") from exc

    async def _register(
        self,
        conversation_id: str,
        directory: int,
        image: StagedImage,
        limits: OperatorAttachmentLimits,
    ) -> OperatorAttachment:
        # Publish before taking the writer lock. A failed registration removes the
        # fresh file. If removal fails, the orphan sweep can collect it later.
        with CancelScope(shield=True):
            attachment_id = uuid.uuid4().hex
            now = time.time()
            with suppress(FileNotFoundError):
                os.stat(attachment_id, dir_fd=directory, follow_symlinks=False)
                raise FileExistsError("An attachment file already has the generated id")
            await run_sync(_publish_file, directory, image.path.name, attachment_id)
            committed = False
            try:
                async with open_db(str(self.store.path())) as db:
                    await db.execute("BEGIN IMMEDIATE")
                    conversation = await (
                        await db.execute(
                            "SELECT 1 FROM studio_operator_conversations "
                            "WHERE id = ? AND status != 'deleted'",
                            (conversation_id,),
                        )
                    ).fetchone()
                    if conversation is None:
                        raise OperatorNotFoundError(_ATTACHMENT_MISSING)
                    await _check_limits(db, conversation_id, image.byte_count, limits)
                    await db.execute(
                        "INSERT INTO studio_operator_attachments "
                        "(id, conversation_id, sha256, byte_count, media_type, width, height, "
                        "created_at, relative_path) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            attachment_id,
                            conversation_id,
                            image.sha256,
                            image.byte_count,
                            image.media_type,
                            image.width,
                            image.height,
                            now,
                            f"{conversation_id}/{attachment_id}",
                        ),
                    )
                    # Native task cancellation cannot retract a commit already queued
                    # on the SQLite worker. Settle it before deciding whether to unlink.
                    commit = asyncio.create_task(db.commit())
                    interrupted = None
                    while not commit.done():
                        try:
                            await shield_quietly(commit)
                        except asyncio.CancelledError as exc:
                            interrupted = exc
                    commit.result()
                    committed = True
                    if interrupted is not None:
                        raise interrupted
            finally:
                if not committed:
                    with suppress(OSError):
                        await run_sync(os.unlink, attachment_id, dir_fd=directory)
        return OperatorAttachment(
            id=attachment_id,
            sha256=image.sha256,
            bytes=image.byte_count,
            media_type=image.media_type,
            width=image.width,
            height=image.height,
            created_at=datetime.fromtimestamp(now, UTC).isoformat(),
        )

    async def read(self, conversation_id: str, attachment_id: str) -> tuple[str, bytes]:
        await self.store.ensure_schema()
        async with open_db(str(self.store.path())) as db:
            row = await _attachment_row(db, conversation_id, attachment_id)
        try:
            return row["media_type"], await run_sync(_read_file, self.root, row)
        except OSError as exc:
            raise OperatorNotFoundError(_ATTACHMENT_MISSING) from exc

    async def delete(self, conversation_id: str, attachment_id: str) -> None:
        await self.store.ensure_schema()
        with CancelScope(shield=True):
            async with open_db(str(self.store.path())) as db:
                await db.execute("BEGIN IMMEDIATE")
                row = await _attachment_row(db, conversation_id, attachment_id)
                await db.execute(
                    "DELETE FROM studio_operator_attachments WHERE id = ?", (row["id"],)
                )
                await db.commit()
            try:
                await run_sync(_unlink_file, self.root, row)
            except OSError as exc:
                # The record is gone but the bytes are still stored, so this is not a success.
                # The sweep tries the file again once it is old enough.
                _log.warning("Could not remove an Operator attachment file.", exc_info=exc)
                raise OperatorStoreError("Could not remove the Operator attachment file.") from exc

    async def sweep(self, *, now: float | None = None) -> None:
        cutoff = (time.time() if now is None else now) - _UNCLAIMED_MAX_AGE
        await self.store.ensure_schema()
        async with open_db(str(self.store.path())) as db:
            while True:
                expired = await (
                    await db.execute(
                        "DELETE FROM studio_operator_attachments WHERE id IN ("
                        "SELECT id FROM studio_operator_attachments "
                        "WHERE first_named_at IS NULL AND created_at <= ? "
                        "ORDER BY created_at LIMIT ?) RETURNING id, conversation_id, relative_path",
                        (cutoff, _SWEEP_BATCH),
                    )
                ).fetchall()
                await db.commit()
                for row in expired:
                    await _sweep_file(_unlink_file, self.root, row)
                if len(expired) < _SWEEP_BATCH:
                    break

            await self._sweep_orphans(db, cutoff)

    async def _sweep_orphans(self, db: Connection, cutoff: float) -> None:
        # Another state database can share this filesystem root. Only inspect
        # directories whose conversations this database owns.
        cursor = ""
        while rows := await (
            await db.execute(
                "SELECT id FROM studio_operator_conversations WHERE id > ? ORDER BY id LIMIT ?",
                (cursor, _SWEEP_BATCH),
            )
        ).fetchall():
            conversations = [row[0] for row in rows]
            cursor = conversations[-1]
            with closing(_older_files(self.root, conversations, cutoff)) as candidates:
                while batch := await run_sync(lambda: tuple(islice(candidates, _SWEEP_BATCH))):
                    paths = [f"{conversation}/{name}" for conversation, name in batch]
                    retained = await (
                        await db.execute(
                            "SELECT relative_path FROM studio_operator_attachments "
                            "WHERE relative_path IN (SELECT value FROM json_each(?))",
                            (json.dumps(paths),),
                        )
                    ).fetchall()
                    referenced = {row[0] for row in retained}
                    for (conversation, name), path in zip(batch, paths, strict=True):
                        if path not in referenced:
                            await _sweep_file(
                                _unlink_older_file, self.root, conversation, name, cutoff
                            )


def _configured_limits() -> OperatorAttachmentLimits:
    """The configured limits; a setting that is not usable is reported by its name."""
    try:
        return OperatorAttachmentLimits.from_environment()
    except ValueError as exc:
        _log.warning("Refused an Operator attachment: %s", exc)
        raise OperatorStoreError(f"Operator attachments are misconfigured: {exc}") from exc


async def _sweep_file(unlink: Callable[..., None], *args: object) -> None:
    """Remove one file, logging a failure so that it does not keep the sweep from the others."""
    try:
        await run_sync(unlink, *args)
    except OSError as exc:
        _log.warning("The sweep could not remove an Operator attachment file.", exc_info=exc)


def _publish_file(directory: int, temporary: str, attachment_id: str) -> None:
    # The sweep uses mtime to distinguish crash leftovers from a recent rename.
    os.utime(temporary, dir_fd=directory, follow_symlinks=False)
    os.rename(temporary, attachment_id, src_dir_fd=directory, dst_dir_fd=directory)
    os.fsync(directory)


def _read_file(root: Path, row: Row) -> bytes:
    conversation_id, attachment_id = _locate(row)
    with _directory(root, conversation_id) as directory:
        fd = os.open(attachment_id, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        with os.fdopen(fd, "rb") as file:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_size != row["byte_count"]:
                raise FileNotFoundError
            content = file.read(info.st_size + 1)
            if len(content) != info.st_size:
                raise FileNotFoundError
            return content


def _unlink_file(root: Path, row: Row) -> None:
    with suppress(FileNotFoundError, NotADirectoryError):
        conversation_id, attachment_id = _locate(row)
        with _directory(root, conversation_id) as directory:
            os.unlink(attachment_id, dir_fd=directory)


def _older_files(root: Path, conversations: list[str], cutoff: float) -> Iterator[tuple[str, str]]:
    for conversation in conversations:
        with suppress(FileNotFoundError, NotADirectoryError):
            with _directory(root, conversation) as directory:
                with os.scandir(directory) as files:
                    for file in files:
                        with suppress(FileNotFoundError):
                            info = file.stat(follow_symlinks=False)
                            if stat.S_ISREG(info.st_mode) and info.st_mtime < cutoff:
                                yield conversation, file.name


def _unlink_older_file(root: Path, conversation: str, name: str, cutoff: float) -> None:
    with suppress(FileNotFoundError, NotADirectoryError):
        with _directory(root, conversation) as directory:
            info = os.stat(name, dir_fd=directory, follow_symlinks=False)
            if stat.S_ISREG(info.st_mode) and info.st_mtime < cutoff:
                os.unlink(name, dir_fd=directory)
