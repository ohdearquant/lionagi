# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import asyncio
import hashlib
import os
import stat
import threading
import time
from datetime import UTC, datetime
from types import SimpleNamespace

import httpx
import pytest

from lionagi import _paths
from lionagi_studio.app import app
from lionagi_studio.operator import attachments as attachment_storage
from lionagi_studio.operator.attachments import OperatorAttachments
from lionagi_studio.operator.store import (
    OPERATOR_STORE_VERSION,
    OperatorNotFoundError,
    OperatorStore,
    OperatorStoreError,
    OperatorValidationError,
)
from lionagi_studio.services import operator
from lionagi_studio_tests.studio.test_operator_image_upload import _PIXEL
from lionhub.orchestration.state_store import open_db
from lionhub.state.db import SCHEMA_VERSION, StateDB

pytestmark = pytest.mark.skipif(
    not hasattr(os, "O_NOFOLLOW") or not hasattr(os, "O_DIRECTORY"),
    reason="attachment storage uses anchored no-follow descriptors",
)


@pytest.fixture
def attachments(tmp_path, monkeypatch):
    store = OperatorStore(tmp_path / "state.sqlite3")
    root = tmp_path / "operator-attachments"
    monkeypatch.setattr(_paths, "LIONAGI_HOME", tmp_path)
    monkeypatch.setattr(operator, "get_operator_coordinator", lambda: SimpleNamespace(store=store))
    monkeypatch.setenv("LIONAGI_STUDIO_AUTH_TOKEN", "fixture-token")
    return OperatorAttachments(store, root)


async def _png():
    yield _PIXEL[:11]
    yield _PIXEL[11:]


async def test_upload_http_scope_and_raw_bytes(attachments):
    own = (await attachments.store.create_conversation())["id"]
    other = (await attachments.store.create_conversation())["id"]
    base = f"/api/operator/conversations/{own}/attachments"
    auth = {"Authorization": "Bearer fixture-token"}
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 54321))
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8765") as client:
        refused = await client.post(base, content=_png(), headers={"Content-Type": "image/png"})
        assert refused.status_code == 401
        assert not attachments.root.exists()
        response = await client.post(
            base, content=_png(), headers={**auth, "Content-Type": "image/jpeg"}
        )
        assert response.status_code == 201
        metadata = response.json()
        assert metadata == {
            "id": metadata["id"],
            "sha256": hashlib.sha256(_PIXEL).hexdigest(),
            "bytes": len(_PIXEL),
            "mediaType": "image/png",
            "width": 1,
            "height": 1,
            "createdAt": metadata["createdAt"],
        }
        assert datetime.fromisoformat(metadata["createdAt"]).tzinfo == UTC
        attachment_id = metadata["id"]
        file = attachments.root / own / attachment_id
        assert file.read_bytes() == _PIXEL
        assert stat.S_IMODE(file.stat().st_mode) == 0o600
        assert stat.S_IMODE(file.parent.stat().st_mode) == 0o700
        assert stat.S_IMODE(attachments.root.stat().st_mode) == 0o700

        response = await client.post(
            base, content=_png(), headers={**auth, "Content-Type": "image/png"}
        )
        assert response.status_code == 201
        same_bytes = response.json()
        assert same_bytes["sha256"] == metadata["sha256"]
        assert same_bytes["id"] != attachment_id

        owner_path = f"{base}/{attachment_id}"
        response = await client.get(owner_path, headers=auth)
        assert response.status_code == 200 and response.content == _PIXEL
        assert response.headers["Content-Type"] == "image/png"
        assert response.headers["X-Content-Type-Options"] == "nosniff"
        assert response.headers["Cache-Control"] == "no-store"

        unknown = await client.get(f"{base}/unknown", headers=auth)
        assert unknown.status_code == 404
        foreign = f"/api/operator/conversations/{other}/attachments/{attachment_id}"
        json_auth = {**auth, "Content-Type": "application/json"}
        for operation, headers in ((client.get, auth), (client.delete, json_auth)):
            response = await operation(foreign, headers=headers)
            assert response.status_code == unknown.status_code
            assert response.json() == unknown.json()
        removed = await client.delete(owner_path, headers=json_auth)
        assert removed.status_code == 204 and not removed.content
        assert not file.exists()
        assert (await client.get(owner_path, headers=auth)).json() == unknown.json()


async def test_root_quota_is_serialized_across_conversations(attachments, monkeypatch):
    actors = [(await attachments.store.create_conversation())["id"] for _ in range(2)]
    monkeypatch.setenv("LIONAGI_STUDIO_OPERATOR_ATTACHMENT_MAX_ROOT_BYTES", str(len(_PIXEL)))
    other = OperatorAttachments(OperatorStore(attachments.store.path()), attachments.root)
    outcomes = await asyncio.gather(
        attachments.upload(actors[0], _png()),
        other.upload(actors[1], _png()),
        return_exceptions=True,
    )
    [failure] = [outcome for outcome in outcomes if isinstance(outcome, OperatorValidationError)]
    assert failure.details == {"reason": "attachment_storage_full"}
    async with open_db(str(attachments.store.path())) as db:
        row = await (
            await db.execute("SELECT COUNT(*), SUM(byte_count) FROM studio_operator_attachments")
        ).fetchone()
    assert tuple(row) == (1, len(_PIXEL))
    [final_file] = [file for file in attachments.root.glob("*/*") if file.is_file()]
    assert final_file.read_bytes() == _PIXEL


@pytest.mark.parametrize(
    ("setting", "limit", "reason"),
    [
        ("MAX_CONVERSATION_COUNT", 1, "attachment_count_exceeded"),
        ("MAX_CONVERSATION_BYTES", len(_PIXEL), "attachment_conversation_bytes_exceeded"),
    ],
)
async def test_per_conversation_quota_refusal_leaves_the_prior_file(
    attachments, monkeypatch, setting, limit, reason
):
    conversation = (await attachments.store.create_conversation())["id"]
    monkeypatch.setenv(f"LIONAGI_STUDIO_OPERATOR_ATTACHMENT_{setting}", str(limit))
    stored = await attachments.upload(conversation, _png())
    with pytest.raises(OperatorValidationError) as failure:
        await attachments.upload(conversation, _png())
    assert failure.value.details == {"reason": reason}
    assert list((attachments.root / conversation).iterdir()) == [
        attachments.root / conversation / stored.id
    ]


async def _unread():
    raise AssertionError("the body of a refused upload was read")
    yield b""  # pragma: no cover


@pytest.mark.parametrize(
    ("setting", "limit", "reason"),
    [
        ("MAX_CONVERSATION_COUNT", 1, "attachment_count_exceeded"),
        ("MAX_CONVERSATION_BYTES", len(_PIXEL), "attachment_conversation_bytes_exceeded"),
        ("MAX_ROOT_BYTES", len(_PIXEL), "attachment_storage_full"),
    ],
)
async def test_a_full_quota_refuses_before_the_body_is_read(
    attachments, monkeypatch, setting, limit, reason
):
    conversation = (await attachments.store.create_conversation())["id"]
    monkeypatch.setenv(f"LIONAGI_STUDIO_OPERATOR_ATTACHMENT_{setting}", str(limit))
    stored = await attachments.upload(conversation, _png())
    with pytest.raises(OperatorValidationError) as failure:
        await attachments.upload(conversation, _unread())
    assert failure.value.details == {"reason": reason}
    assert list((attachments.root / conversation).iterdir()) == [
        attachments.root / conversation / stored.id
    ]
    assert attachment_storage._STAGING == {}


async def test_staged_bytes_count_against_the_storage_limit(attachments, monkeypatch):
    first, second = [(await attachments.store.create_conversation())["id"] for _ in range(2)]
    monkeypatch.setenv("LIONAGI_STUDIO_OPERATOR_ATTACHMENT_MAX_ROOT_BYTES", str(len(_PIXEL) + 10))
    started, resume = asyncio.Event(), asyncio.Event()

    async def held():
        yield _PIXEL[:11]
        started.set()
        await resume.wait()
        yield _PIXEL[11:]

    older = asyncio.create_task(attachments.upload(first, held()))
    await started.wait()
    # The newer upload fits on its own but not beside the older one's staged bytes, so it is
    # refused while streaming; the older upload, which fits, is never refused because of it.
    with pytest.raises(OperatorValidationError) as failure:
        await attachments.upload(second, _png())
    assert failure.value.details == {"reason": "attachment_storage_full"}
    assert list((attachments.root / second).iterdir()) == []
    resume.set()
    stored = await older
    assert (attachments.root / first / stored.id).read_bytes() == _PIXEL
    assert attachment_storage._STAGING == {}


async def test_an_upload_registered_while_another_stages_counts_against_it(
    attachments, monkeypatch
):
    first, second = [(await attachments.store.create_conversation())["id"] for _ in range(2)]
    # Both bodies fit while both are staging, but not once both are stored.
    limit = 2 * len(_PIXEL) - 1
    assert 11 + len(_PIXEL) <= limit
    monkeypatch.setenv("LIONAGI_STUDIO_OPERATOR_ATTACHMENT_MAX_ROOT_BYTES", str(limit))
    started, resume = asyncio.Event(), asyncio.Event()
    drained = False

    async def held():
        nonlocal drained
        yield _PIXEL[:11]
        started.set()
        await resume.wait()
        yield _PIXEL[11:]
        drained = True

    older = asyncio.create_task(attachments.upload(first, held()))
    await started.wait()
    newer = await attachments.upload(second, _png())
    assert (attachments.root / second / newer.id).read_bytes() == _PIXEL
    resume.set()
    # The older upload now counts the newer one's stored bytes, so it is refused while its
    # body streams instead of staging all of it and failing only when it registers.
    with pytest.raises(OperatorValidationError) as failure:
        await older
    assert failure.value.details == {"reason": "attachment_storage_full"}
    assert not drained
    assert list((attachments.root / first).iterdir()) == []
    assert attachment_storage._STAGING == {}


async def test_deleted_conversation_size_and_file_links_are_all_hidden(attachments, tmp_path):
    conversation = (await attachments.store.create_conversation())["id"]
    attachment = await attachments.upload(conversation, _png())
    file = attachments.root / conversation / attachment.id
    file.write_bytes(_PIXEL + b"changed size")
    with pytest.raises(OperatorNotFoundError, match="Operator attachment not found"):
        await attachments.read(conversation, attachment.id)
    file.unlink()
    external = tmp_path / "outside"
    external.write_bytes(_PIXEL)
    file.symlink_to(external)
    with pytest.raises(OperatorNotFoundError, match="Operator attachment not found"):
        await attachments.read(conversation, attachment.id)
    file.unlink()
    file.write_bytes(_PIXEL)
    async with open_db(str(attachments.store.path())) as db:
        await db.execute(
            "UPDATE studio_operator_conversations SET status = 'deleted' WHERE id = ?",
            (conversation,),
        )
        await db.commit()
    assert file.exists()
    for method in (attachments.read, attachments.delete):
        with pytest.raises(OperatorNotFoundError, match="Operator attachment not found"):
            await method(conversation, attachment.id)


async def test_sweep_keeps_used_records_and_fresh_orphans(attachments):
    conversation = (await attachments.store.create_conversation())["id"]
    expired, used = [await attachments.upload(conversation, _png()) for _ in range(2)]
    now = time.time()
    older = now - 25 * 60 * 60
    async with open_db(str(attachments.store.path())) as db:
        await db.execute("UPDATE studio_operator_attachments SET created_at = ?", (older,))
        await db.execute(
            "UPDATE studio_operator_attachments SET first_named_at = ? WHERE id = ?",
            (older, used.id),
        )
        await db.commit()
    directory = attachments.root / conversation
    old_orphan, fresh_orphan = directory / ".upload-old", directory / ".upload-fresh"
    for orphan in (old_orphan, fresh_orphan):
        orphan.write_bytes(_PIXEL)
    os.utime(old_orphan, (older, older))
    await attachments.sweep(now=now)

    assert set(directory.iterdir()) == {fresh_orphan, directory / used.id}
    assert await attachments.read(conversation, used.id) == ("image/png", _PIXEL)
    with pytest.raises(OperatorNotFoundError, match="Operator attachment not found"):
        await attachments.read(conversation, expired.id)


async def test_sweep_leaves_other_state_databases_files_alone(attachments, tmp_path):
    other = OperatorAttachments(OperatorStore(tmp_path / "other.sqlite3"), attachments.root)
    own_id = (await attachments.store.create_conversation())["id"]
    other_id = (await other.store.create_conversation())["id"]
    own_attachment = await attachments.upload(own_id, _png())
    other_attachment = await other.upload(other_id, _png())
    own_dir = attachments.root / own_id
    other_dir = attachments.root / other_id
    orphans = [directory / ".upload-orphan" for directory in (own_dir, other_dir)]
    now = time.time()
    older = now - 25 * 60 * 60
    for orphan in orphans:
        orphan.write_bytes(_PIXEL)
        os.utime(orphan, (older, older))
    os.utime(other_dir / other_attachment.id, (older, older))

    await attachments.sweep(now=now)

    assert set(own_dir.iterdir()) == {own_dir / own_attachment.id}
    assert set(other_dir.iterdir()) == {orphans[1], other_dir / other_attachment.id}
    assert await other.read(other_id, other_attachment.id) == ("image/png", _PIXEL)


async def _stored_ids(attachments):
    async with open_db(str(attachments.store.path())) as db:
        rows = await (await db.execute("SELECT id FROM studio_operator_attachments")).fetchall()
    return [row[0] for row in rows]


async def test_conversation_write_commits_while_publish_is_blocked(attachments, monkeypatch):
    store = attachments.store
    conversation = (await store.create_conversation())["id"]
    loop = asyncio.get_running_loop()
    started, release = asyncio.Event(), threading.Event()
    publish = attachment_storage._publish_file

    def held(*args):
        loop.call_soon_threadsafe(started.set)
        assert release.wait(15), "publisher was never released"
        publish(*args)

    monkeypatch.setattr(attachment_storage, "_publish_file", held)
    upload = asyncio.create_task(attachments.upload(conversation, _png()))
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        write = asyncio.create_task(store.update_conversation(conversation, title="during upload"))
        done, _ = await asyncio.wait({write}, timeout=3)
        visible = await store.get_conversation(conversation)
    finally:
        release.set()
        await upload
    updated = await write
    assert write in done
    assert visible["title"] == updated["title"] == "during upload"


@pytest.mark.parametrize("unlink_fails", [False, True])
async def test_limit_after_publish_removes_file_or_leaves_it_for_sweep(
    attachments, monkeypatch, unlink_fails
):
    conversation = (await attachments.store.create_conversation())["id"]
    directory = attachments.root / conversation
    monkeypatch.setenv("LIONAGI_STUDIO_OPERATOR_ATTACHMENT_MAX_CONVERSATION_COUNT", "1")
    totals = attachment_storage._stored_totals
    unlink = os.unlink
    attempts = []

    async def full_at_registration(db, conversation_id):
        if db.in_transaction:
            [published] = directory.iterdir()
            assert not published.name.startswith(".upload-")
            assert published.read_bytes() == _PIXEL
            return 1, 0, 0
        return await totals(db, conversation_id)

    def refuse_once(name, *, dir_fd=None):
        if not attempts and not str(name).startswith(".upload-"):
            attempts.append(name)
            raise PermissionError("could not unlink")
        return unlink(name, dir_fd=dir_fd)

    monkeypatch.setattr(attachment_storage, "_stored_totals", full_at_registration)
    with monkeypatch.context() as patch:
        if unlink_fails:
            patch.setattr(os, "unlink", refuse_once)
        with pytest.raises(OperatorValidationError) as failure:
            await attachments.upload(conversation, _png())
    assert failure.value.details == {"reason": "attachment_count_exceeded"}
    assert await _stored_ids(attachments) == []
    if unlink_fails:
        [orphan] = directory.iterdir()
        assert attempts == [orphan.name]
        await attachments.sweep(now=orphan.stat().st_mtime + 25 * 60 * 60)
    assert list(directory.iterdir()) == []


async def test_two_uploads_competing_for_one_slot_keep_only_the_winner(attachments, monkeypatch):
    conversation = (await attachments.store.create_conversation())["id"]
    monkeypatch.setenv("LIONAGI_STUDIO_OPERATOR_ATTACHMENT_MAX_CONVERSATION_COUNT", "1")
    started, resume = asyncio.Event(), asyncio.Event()
    published = []
    publish = attachment_storage._publish_file

    def record(directory, temporary, attachment_id):
        publish(directory, temporary, attachment_id)
        published.append(attachment_id)

    async def held():
        started.set()
        await resume.wait()
        yield _PIXEL

    monkeypatch.setattr(attachment_storage, "_publish_file", record)
    first = asyncio.create_task(attachments.upload(conversation, held()))
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        # Separate staging counters model another process sharing this database.
        with monkeypatch.context() as patch:
            patch.setattr(attachment_storage, "_STAGING", {})
            winner = await attachments.upload(conversation, _png())
    finally:
        resume.set()
    with pytest.raises(OperatorValidationError) as failure:
        await first
    assert failure.value.details == {"reason": "attachment_count_exceeded"}
    assert len(set(published)) == 2 and winner.id in published
    assert await _stored_ids(attachments) == [winner.id]
    [only] = (attachments.root / conversation).iterdir()
    assert only.name == winner.id and only.read_bytes() == _PIXEL


@pytest.mark.parametrize("error", [OSError, asyncio.CancelledError])
async def test_failed_commit_removes_the_published_file(attachments, monkeypatch, error):
    conversation = (await attachments.store.create_conversation())["id"]
    directory = attachments.root / conversation
    attempts = []

    async def fail(db):
        [published] = directory.iterdir()
        row = await (await db.execute("SELECT id FROM studio_operator_attachments")).fetchone()
        assert db.in_transaction and row[0] == published.name
        attempts.append(published.name)
        raise error("commit interrupted")

    monkeypatch.setattr(attachment_storage.Connection, "commit", fail)
    expected = OperatorStoreError if error is OSError else error
    with pytest.raises(expected):
        await attachments.upload(conversation, _png())
    assert len(attempts) == 1
    assert await _stored_ids(attachments) == []
    assert list(directory.iterdir()) == []


async def test_cancellation_after_commit_keeps_the_file_the_row_names(attachments, monkeypatch):
    conversation = (await attachments.store.create_conversation())["id"]
    commit = attachment_storage.Connection.commit
    saved, resume = asyncio.Event(), asyncio.Event()

    async def delayed_reply(db):
        await commit(db)
        saved.set()
        await resume.wait()

    monkeypatch.setattr(attachment_storage.Connection, "commit", delayed_reply)
    upload = asyncio.create_task(attachments.upload(conversation, _png()))
    try:
        await asyncio.wait_for(saved.wait(), timeout=5)
        upload.cancel()
    finally:
        resume.set()
    with pytest.raises(asyncio.CancelledError):
        await upload
    [saved_id] = await _stored_ids(attachments)
    assert (attachments.root / conversation / saved_id).read_bytes() == _PIXEL


async def test_failed_row_write_leaves_sweepable_orphan(attachments, monkeypatch):
    conversation = (await attachments.store.create_conversation())["id"]
    publish = attachment_storage._publish_file

    def interrupted(directory, temporary, attachment_id):
        publish(directory, temporary, attachment_id)
        raise OSError("interrupted after rename")

    monkeypatch.setattr(attachment_storage, "_publish_file", interrupted)
    with pytest.raises(OperatorStoreError, match="Could not store"):
        await attachments.upload(conversation, _png())
    [orphan] = list((attachments.root / conversation).iterdir())
    assert orphan.read_bytes() == _PIXEL
    with pytest.raises(OperatorNotFoundError, match="Operator attachment not found"):
        await attachments.read(conversation, orphan.name)
    await attachments.sweep(now=orphan.stat().st_mtime + 25 * 60 * 60)
    assert not orphan.exists()


def _logged_errors(caplog):
    return [record.exc_info[1] for record in caplog.records if record.exc_info]


@pytest.mark.parametrize("value", ["lots", "0"])
async def test_an_unusable_limit_is_reported_as_configuration(
    attachments, monkeypatch, caplog, value
):
    conversation = (await attachments.store.create_conversation())["id"]
    name = "LIONAGI_STUDIO_OPERATOR_ATTACHMENT_MAX_ROOT_BYTES"
    monkeypatch.setenv(name, value)
    with pytest.raises(OperatorStoreError, match=f"misconfigured: {name} must be"):
        await attachments.upload(conversation, _unread())
    assert name in caplog.text
    assert attachment_storage._STAGING == {}


async def test_a_storage_failure_logs_its_cause(attachments, monkeypatch, caplog):
    conversation = (await attachments.store.create_conversation())["id"]
    cause = OSError("disk is gone")

    def fail(*args):
        raise cause

    monkeypatch.setattr(attachment_storage, "_publish_file", fail)
    with pytest.raises(OperatorStoreError, match="^Could not store the Operator attachment.$"):
        await attachments.upload(conversation, _png())
    assert _logged_errors(caplog) == [cause]


async def test_a_delete_that_leaves_the_file_is_an_error_and_logs_its_cause(
    attachments, monkeypatch, caplog
):
    conversation = (await attachments.store.create_conversation())["id"]
    stored = await attachments.upload(conversation, _png())
    cause = PermissionError("could not unlink")

    def fail(*args):
        raise cause

    monkeypatch.setattr(attachment_storage, "_unlink_file", fail)
    with pytest.raises(OperatorStoreError, match="Could not remove"):
        await attachments.delete(conversation, stored.id)
    assert _logged_errors(caplog) == [cause]
    assert (attachments.root / conversation / stored.id).exists()
    assert await _stored_ids(attachments) == []


@pytest.mark.parametrize("unclaimed", [True, False])
async def test_a_file_the_sweep_cannot_remove_does_not_keep_it_from_the_others(
    attachments, monkeypatch, caplog, unclaimed
):
    conversation = (await attachments.store.create_conversation())["id"]
    directory = attachments.root / conversation
    names = [(await attachments.upload(conversation, _png())).id for _ in range(3)]
    if not unclaimed:
        async with open_db(str(attachments.store.path())) as db:
            await db.execute("DELETE FROM studio_operator_attachments")
            await db.commit()
    unlink = os.unlink
    refused = []

    def refuse_first(name, *, dir_fd=None):
        if not refused or name == refused[0]:
            refused.append(name)
            raise PermissionError("could not unlink")
        return unlink(name, dir_fd=dir_fd)

    with monkeypatch.context() as patch:
        patch.setattr(os, "unlink", refuse_first)
        await attachments.sweep(now=time.time() + 25 * 60 * 60)
    assert refused[0] in names
    assert [file.name for file in directory.iterdir()] == [refused[0]]
    errors = _logged_errors(caplog)
    assert errors and all(isinstance(error, PermissionError) for error in errors)


async def test_a_failed_sweep_is_logged_with_its_cause(attachments, monkeypatch, caplog):
    cause = RuntimeError("sweep broke")

    async def fail(self):
        raise cause

    async def stop(_seconds):
        raise asyncio.CancelledError

    monkeypatch.setattr(OperatorAttachments, "sweep", fail)
    monkeypatch.setattr(operator, "sleep", stop)
    with pytest.raises(asyncio.CancelledError):
        await operator._sweep_attachments()
    assert _logged_errors(caplog) == [cause]


async def test_operator_attachment_schema_keeps_native_state_version(tmp_path):
    path = str(tmp_path / "state.sqlite3")
    async with open_db(path) as db:
        await db.execute("PRAGMA user_version = 2")
        await db.commit()
    store = OperatorStore(path)
    await store.ensure_schema()
    async with StateDB(url=path):
        async with open_db(path) as db:
            operator_version = await (await db.execute("PRAGMA user_version")).fetchone()
            native_version = await (
                await db.execute("SELECT value FROM schema_meta WHERE key = 'version'")
            ).fetchone()
            attachment_columns = await (
                await db.execute("PRAGMA table_info(studio_operator_attachments)")
            ).fetchall()
    assert operator_version[0] == OPERATOR_STORE_VERSION == 3
    assert str(native_version[0]) == SCHEMA_VERSION
    assert {column["name"] for column in attachment_columns} == {
        "id",
        "conversation_id",
        "sha256",
        "byte_count",
        "media_type",
        "width",
        "height",
        "created_at",
        "first_named_at",
        "relative_path",
    }
