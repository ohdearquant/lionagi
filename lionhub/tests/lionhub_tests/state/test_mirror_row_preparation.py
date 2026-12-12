"""Both transcript mirrors store a bounded message as its preview behind a pointer to
its own source: the pointer names the adapter's source kind and session uid, and the
preview is computed from the row exactly as the unbounded write stores it."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from lionhub.state import claude_mirror, codex_mirror
from lionhub.state._mirror_common import SourceLine, bound_mirror_content
from lionhub.state.db import StateDB
from tests._mirror_test_support import _assistant

CLAUDE_UID = "11111111-2222-3333-4444-555555555555"
ROLLOUT_UID = "0199aaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
LONG_TEXT = "a message long enough to be cut by the preview bound"
PREVIEW_CHARS = 8


def _write(path: Path, lines: list[dict]) -> list[tuple[int, int, str]]:
    sources: list[tuple[int, int, str]] = []
    offset = 0
    blob = b""
    for line in lines:
        raw = (json.dumps(line) + "\n").encode()
        sources.append((offset, len(raw) - 1, hashlib.sha256(raw[:-1]).hexdigest()))
        offset += len(raw)
        blob += raw
    path.write_bytes(blob)
    return sources


def _claude_input() -> list[dict]:
    return [
        {
            "type": "user",
            "uuid": "u1",
            "timestamp": "2026-06-20T00:00:00.000Z",
            "sessionId": CLAUDE_UID,
            "message": {"role": "user", "content": [{"type": "text", "text": LONG_TEXT}]},
        }
    ]


def _codex_input() -> list[dict]:
    return [
        {
            "type": "session_meta",
            "timestamp": "2026-07-29T12:00:00Z",
            "payload": {"id": ROLLOUT_UID, "cwd": "/x"},
        },
        {
            "type": "response_item",
            "timestamp": "2026-07-29T12:00:01Z",
            "payload": {
                "type": "message",
                "role": "user",
                "id": "m1",
                "content": [{"text": LONG_TEXT}],
            },
        },
    ]


async def _mirror(adapter: str, db: StateDB, lines, path: Path, sources, max_preview_chars):
    if adapter == "claude":
        await claude_mirror.mirror_session(
            db,
            session_uid=CLAUDE_UID,
            events=lines,
            tool_names={},
            source_path=str(path),
            event_sources=sources,
            max_preview_chars=max_preview_chars,
        )
        return claude_mirror.session_db_id(CLAUDE_UID)
    await codex_mirror.mirror_session(
        db,
        rollout_uid=ROLLOUT_UID,
        records=lines,
        tool_names={},
        source_path=str(path),
        event_sources=sources,
        max_preview_chars=max_preview_chars,
    )
    return codex_mirror.session_db_id(ROLLOUT_UID)


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["sqlite", "postgresql"])
async def test_mirror_count_reads_only_matching_identities(backend, tmp_path, request, monkeypatch):
    from contextlib import AsyncExitStack
    from uuid import uuid4

    from sqlalchemy import event
    from sqlalchemy.engine import Engine, make_url

    from lionhub.state import db as db_mod
    from lionhub.state._mirror_common import _count_mirrored_sessions

    from .conftest import _manage_runner_database, _runner_database_url

    async with AsyncExitStack() as cleanup:
        if backend == "postgresql":
            admin = request.getfixturevalue("pg_url")
            target = _runner_database_url(
                make_url(admin).set(database="mirror_count"), uuid4().hex[:16], "main"
            )
            assert await _manage_runner_database(admin, target, create=True)
            cleanup.push_async_callback(_manage_runner_database, admin, target, create=False)
        else:
            target = str(tmp_path / "state.db")
        monkeypatch.setattr(
            db_mod, "settings", db_mod.settings.model_copy(update={"LIONAGI_STATE_DB_URL": target})
        )
        if backend == "sqlite":
            assert await _count_mirrored_sessions() == 0
            assert not Path(target).exists()

        async with StateDB() as db:
            for adapter, lines in (("claude", _claude_input()), ("codex", _codex_input())):
                path = tmp_path / f"{adapter}.jsonl"
                await _mirror(adapter, db, lines, path, _write(path, lines), None)
                path.unlink()

            # A native row can name the very same provider session.
            await db.create_progression("native")
            await db.create_session(
                {
                    "id": "native",
                    "cc_session_id": CLAUDE_UID,
                    "progression_id": "native",
                    "created_at": 1,
                    "node_metadata": {"process_identity_mode": "external"},
                }
            )
            await db.create_branch(
                {
                    "id": "native-branch",
                    "session_id": "native",
                    "progression_id": "native",
                    "created_at": 1,
                }
            )

            statements = []

            def observe(conn, cursor, statement, params, context, many):
                statements.append(statement.lower())

            event.listen(Engine, "before_cursor_execute", observe)
            try:
                assert await _count_mirrored_sessions(page_size=1) == 2
            finally:
                event.remove(Engine, "before_cursor_execute", observe)
            assert not any("messages" in sql or "dispatch_outbox" in sql for sql in statements)
            assert not any(
                sql.lstrip().startswith(("insert", "update", "delete", "create", "alter"))
                for sql in statements
            )
            (query,) = (sql for sql in statements if "join branches" in sql)
            assert "node_metadata" not in query.split("from sessions")[0]

            # An incomplete branch and unrelated imports are not intact mirror identities.
            sid = claude_mirror.session_db_id(CLAUDE_UID)
            await db.execute(
                "UPDATE branches SET progression_id='native' WHERE session_id=?", (sid,)
            )
            assert await _count_mirrored_sessions() == 1
            await db.execute(
                "UPDATE branches SET progression_id=? WHERE session_id=?",
                (claude_mirror._det(CLAUDE_UID, "bprog"), sid),
            )
            assert await _count_mirrored_sessions() == 2
            await db.execute("UPDATE sessions SET source_kind='imported_fs' WHERE id=?", (sid,))
            assert await _count_mirrored_sessions() == 1
            await db.execute(
                "UPDATE sessions SET node_metadata=NULL WHERE id=?",
                (codex_mirror.session_db_id(ROLLOUT_UID),),
            )
            assert await _count_mirrored_sessions() == 0


def _loaded(value):
    return json.loads(value) if isinstance(value, str) else value


async def _rows(db: StateDB, sid: str) -> list[dict]:
    session = await db.get_session(sid)
    rows = []
    for mid in await db.get_progression(session["progression_id"]):
        row = dict(await db.get_message(mid))
        row["content"] = _loaded(row["content"])
        row["node_metadata"] = _loaded(row.get("node_metadata")) or {}
        rows.append(row)
    return rows


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("adapter", "build", "source_kind", "session_uid", "source_index"),
    [
        ("claude", _claude_input, "claude_jsonl", CLAUDE_UID, 0),
        ("codex", _codex_input, "codex_jsonl", ROLLOUT_UID, 1),
    ],
)
async def test_a_bounded_row_is_the_unbounded_row_behind_its_own_source(
    tmp_path: Path, adapter, build, source_kind, session_uid, source_index
) -> None:
    lines = build()
    path = tmp_path / "transcript.jsonl"
    sources = _write(path, lines)

    async with StateDB(f"sqlite+aiosqlite:///{tmp_path / 'unbounded.db'}") as db:
        sid = await _mirror(adapter, db, lines, path, sources, None)
        unbounded = await _rows(db, sid)
    async with StateDB(f"sqlite+aiosqlite:///{tmp_path / 'bounded.db'}") as db:
        await _mirror(adapter, db, lines, path, sources, PREVIEW_CHARS)
        bounded = await _rows(db, sid)

    assert len(unbounded) == len(bounded) == 1
    full, cut = unbounded[0], bounded[0]
    assert "mirror_source" not in full["node_metadata"]
    offset, byte_count, sha = sources[source_index]
    preview, pointer = bound_mirror_content(
        full["content"],
        full["id"],
        SourceLine(
            value=lines[source_index],
            source_path=str(path),
            source_offset=offset,
            source_byte_count=byte_count,
            source_sha256=sha,
        ),
        source_kind=source_kind,
        source_session_uid=session_uid,
        max_preview_chars=PREVIEW_CHARS,
    )
    assert pointer["truncated"] is True
    assert cut["id"] == full["id"]
    assert cut["content"] == preview
    assert cut["node_metadata"] == {**full["node_metadata"], "mirror_source": pointer}


@pytest.mark.asyncio
@pytest.mark.parametrize(("adapter", "build"), [("claude", _claude_input), ("codex", _codex_input)])
async def test_a_message_without_a_source_line_is_stored_whole_under_a_bound(
    tmp_path: Path, adapter, build
) -> None:
    lines = build()
    path = tmp_path / "transcript.jsonl"
    _write(path, lines)

    async with StateDB(f"sqlite+aiosqlite:///{tmp_path / 'unbounded.db'}") as db:
        sid = await _mirror(adapter, db, lines, path, None, None)
        unbounded = await _rows(db, sid)
    async with StateDB(f"sqlite+aiosqlite:///{tmp_path / 'bounded.db'}") as db:
        await _mirror(adapter, db, lines, path, None, PREVIEW_CHARS)
        bounded = await _rows(db, sid)

    assert len(unbounded) == len(bounded) == 1
    assert bounded[0]["content"] == unbounded[0]["content"]
    assert "mirror_source" not in bounded[0]["node_metadata"]


@pytest.mark.asyncio
async def test_claude_assistant_attribution_follows_each_source_event_through_replay(tmp_path):
    from lionhub.state._mirror_common import content_sha256

    first = _assistant(
        "a1",
        [
            {"type": "text", "text": "first fragment"},
            {"type": "tool_use", "id": "t1", "name": "noop", "input": {}},
            {"type": "text", "text": "second fragment"},
        ],
    )
    first["message"].update(
        model="claude-model-a",
        id="msg_1",
        usage={"input_tokens": 5, "output_tokens": 0, "cache_read_input_tokens": 2},
    )
    second = _assistant("a2", [{"type": "text", "text": "switched"}])
    second["message"].update(
        model="claude-model-b", id="msg_2", usage={"cache_creation_input_tokens": 4}
    )
    update = _assistant("a3", [{"type": "text", "text": "another observation"}])
    update["message"].update(model="claude-model-a", id="msg_1", usage={"output_tokens": 12})
    missing = _assistant("a4", [{"type": "text", "text": "unattributed"}])
    del missing["message"]["model"]
    events = [first, second, update, missing]
    path = tmp_path / "example.jsonl"
    sources = _write(path, events)
    raw = path.read_bytes()
    sid = claude_mirror.session_db_id(CLAUDE_UID)
    async with StateDB(tmp_path / "state.db") as db:

        async def ingest():
            await claude_mirror.mirror_session(
                db,
                session_uid=CLAUDE_UID,
                events=events,
                tool_names={},
                model="session-default",
                source_path=str(path),
                event_sources=sources,
                max_preview_chars=4,
            )
            return await _rows(db, sid)

        rows = await ingest()
        assert rows == await ingest()
        assert (await db.get_session(sid))["model"] == "session-default"

    assert path.read_bytes() == raw
    expected = {
        "version": 1,
        "source": "claude_jsonl",
        "served_model": "claude-model-a",
        "source_event_id": "a1",
        "provider_message_id": "msg_1",
    }
    assert [r["node_metadata"].get("mirror_attribution") for r in rows] == [
        {**expected, "usage": first["message"]["usage"]},
        None,  # tool call between the two text fragments
        expected,
        {
            **expected,
            "served_model": "claude-model-b",
            "source_event_id": "a2",
            "provider_message_id": "msg_2",
            "usage": {"cache_creation_input_tokens": 4},
        },
        {**expected, "source_event_id": "a3", "usage": {"output_tokens": 12}},
        None,
    ]
    for row, i in zip(rows, [0, 0, 0, 1, 2, 3], strict=True):
        pointer = row["node_metadata"]["mirror_source"]
        start, length, digest = sources[i]
        assert (
            pointer["source_sha256"]
            == hashlib.sha256(raw[start : start + length]).hexdigest()
            == digest
        )
    for row, text in zip(
        [rows[0], rows[2], *rows[3:]],
        ["first fragment", "second fragment", "switched", "another observation", "unattributed"],
        strict=True,
    ):
        assert row["content"]["assistant_response"] == text[:4]
        assert row["node_metadata"]["mirror_source"]["content_sha256"] == content_sha256(
            {**row["content"], "assistant_response": text}
        )


@pytest.mark.parametrize(
    ("event_fields", "message_fields"),
    [
        ({}, {"model": None}),
        ({}, {"model": {"label": "model"}}),
        ({}, {"model": "model\n"}),
        ({}, {"model": "unknown"}),
        ({}, {"model": "<synthetic>"}),
        ({}, {"model": "a" * 129}),
        ({}, {"model": "https://example.invalid/model"}),
        ({}, {"model": "token-example"}),
        ({"isSynthetic": True}, {}),
        ({"isApiErrorMessage": True}, {}),
        ({}, {"role": "user"}),
    ],
)
def test_claude_unobserved_assistant_model_keeps_its_text_without_attribution(
    event_fields, message_fields
):

    event = _assistant("a1", [{"type": "text", "text": "visible text"}])
    event.update(event_fields)
    event["message"].update(message_fields)
    row = claude_mirror.messages_for_event(event, CLAUDE_UID, {})[0].to_dict(mode="db")
    assert row["content"]["assistant_response"] == "visible text"
    assert "mirror_attribution" not in row["node_metadata"]
    assert ("mirror_provider_error" in row["node_metadata"]) == bool(event.get("isApiErrorMessage"))


@pytest.mark.parametrize(
    ("event_id", "message_id", "usage", "expected"),
    [
        (
            "a1",
            "msg_1",
            {
                "input_tokens": True,
                "output_tokens": -1,
                "cache_read_input_tokens": 1.5,
                "cache_creation_input_tokens": 2**63,
                "private_note": "discard",
            },
            None,
        ),
        (
            "a1",
            "msg_1",
            {"output_tokens": 2**63 - 1, "cache_read_input_tokens": "3"},
            {"output_tokens": 2**63 - 1},
        ),
        ("a1", "msg_1", [], None),
        ("a1", None, {"input_tokens": 3}, None),
        (None, "msg_1", {"input_tokens": 3}, None),
    ],
)
def test_claude_usage_requires_identified_source_and_observed_counts(
    event_id, message_id, usage, expected
):

    event = _assistant(event_id, [{"type": "text", "text": "example"}])
    event["message"].update(id=message_id, usage=usage)
    row = claude_mirror.messages_for_event(event, CLAUDE_UID, {})[0].to_dict(mode="db")
    observed = row["node_metadata"]["mirror_attribution"]
    assert observed["served_model"] == event["message"]["model"]
    assert observed.get("source_event_id") == event_id
    assert observed.get("provider_message_id") == message_id
    assert observed.get("usage") == expected


def test_claude_mirror_attributes_only_emitted_assistant_text():
    events = [
        _claude_input()[0],
        _assistant("a1", [{"type": "tool_use", "id": "t1", "name": "noop", "input": {}}]),
        _assistant("a2", [{"type": "thinking", "thinking": "example"}]),
    ]
    rows = []
    for event in events:
        event["message"].update(model="claude-model-a", id="msg_1", usage={"input_tokens": 8})
        rows.extend(claude_mirror.messages_for_event(event, CLAUDE_UID, {}))
    assert [type(row).__name__ for row in rows] == ["Instruction", "ActionRequest"]
    assert all("mirror_attribution" not in row.metadata for row in rows)
