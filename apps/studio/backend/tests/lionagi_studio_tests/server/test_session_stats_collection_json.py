# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Captured progression JSON avoids redundant statistics encoding without changing membership."""

from __future__ import annotations

import json
import random
import resource
import sqlite3
import time
import tracemalloc
from contextlib import asynccontextmanager, closing, contextmanager

import pytest

import lionhub.state.db as state_db_mod
from tests._state_seed import seed_progression_session

aiosqlite = pytest.importorskip("aiosqlite", reason="aiosqlite not installed")

from lionhub.serve.daemon.services import sessions as svc  # noqa: E402
from lionhub.state.db import StateDB  # noqa: E402


@pytest.mark.parametrize(
    "ids, raw, reusable",
    [
        (["a", "bc"], '["a","bc"]', True),
        (["a", "bc"], '["a", "bc"]', True),
        # Whitespace beyond the default encoding's size would inflate the bind.
        (["a", "bc"], '[ "a", "bc" ]', False),
        # Non-ASCII and escaped members can decode differently, so they are never reused.
        (["é"], '["é"]', False),
        (["é"], '["\\u00e9"]', False),
        (["a\\b"], '["a\\\\b"]', False),
        ([], "[]", False),
        (["a"], None, False),
    ],
)
def test_reusable_collection_json_only_accepts_exact_sqlite_membership(ids, raw, reusable):
    result = svc._reusable_collection_json(raw, ids)
    assert (result is not None) is reusable
    if result is not None:
        with sqlite3.connect(":memory:") as conn:
            members = [row[0] for row in conn.execute("SELECT value FROM json_each(?)", (result,))]
        assert members == ids


def test_reusable_collection_json_preserves_seeded_sqlite_membership():
    generator = random.Random(3991)
    tokens = ("", "beta", "id0", "id1", "with space", "z")
    query = "SELECT value FROM json_each(?) ORDER BY key"

    with closing(sqlite3.connect(":memory:")) as conn:
        for _ in range(64):
            ids = ["z", "a", "z", *generator.choices(tokens, k=6)]
            default = json.dumps(ids)
            compact = json.dumps(ids, separators=(",", ":"))
            default_members = [row[0] for row in conn.execute(query, (default,))]
            for raw in (default, compact):
                reused = svc._reusable_collection_json(raw, ids)
                assert reused == raw
                assert [row[0] for row in conn.execute(query, (reused,))] == ids == default_members

            escaped = compact.replace('"a"', r'"\u0061"', 1)
            assert json.loads(escaped) == ids
            assert len(escaped) <= len(default)
            assert svc._reusable_collection_json(escaped, ids) is None

            indented = json.dumps(ids, indent=2)
            assert len(indented) > len(default)
            assert svc._reusable_collection_json(indented, ids) is None

            unicode_ids = [*ids, "é"]
            literal_unicode = json.dumps(unicode_ids, ensure_ascii=False, separators=(",", ":"))
            assert svc._reusable_collection_json(literal_unicode, unicode_ids) is None


@pytest.fixture
def store(tmp_path, monkeypatch):
    path = tmp_path / "state.db"
    monkeypatch.setattr(state_db_mod, "DEFAULT_DB_PATH", path)
    monkeypatch.setattr(svc, "store_path", lambda: str(path))
    return path


async def _seed(path, members_by_branch, *, raw_by_branch=None, rows=None):
    if rows is None:
        unique = dict.fromkeys(
            mid for members in members_by_branch for mid in members if isinstance(mid, str)
        )
        rows = [
            (mid, "assistant" if index % 2 else "user", float(index + 1))
            for index, mid in enumerate(unique)
        ]
    async with StateDB(path) as db:
        await seed_progression_session(
            db,
            id="session",
            progression_id="session-pool",
            created_at=100.0,
            updated_at=100.0,
            status="completed",
            name="session",
        )
        for index, members in enumerate(members_by_branch):
            await db.create_progression(f"branch-{index}-pool")
            await db.create_branch(
                {
                    "id": f"branch-{index}",
                    "session_id": "session",
                    "progression_id": f"branch-{index}-pool",
                    "created_at": float(index),
                    "name": "branch",
                }
            )
        if rows:
            await db.insert_messages(
                [
                    {
                        "id": mid,
                        "created_at": created,
                        "role": role,
                        "content": {"text": "message"},
                        "node_metadata": {},
                    }
                    for mid, role, created in rows
                ]
            )
    raw_by_branch = raw_by_branch or [json.dumps(members) for members in members_by_branch]
    async with aiosqlite.connect(str(path)) as writer:
        mode = await (await writer.execute("PRAGMA journal_mode=WAL")).fetchone()
        assert mode[0] == "wal"
        for index, raw in enumerate(raw_by_branch):
            await writer.execute(
                "UPDATE progressions SET collection = ? WHERE id = ?",
                (raw, f"branch-{index}-pool"),
            )
        await writer.commit()
    return raw_by_branch


class _StatsMeter:
    """Counts actual encoder inputs, SQL binds and VM work; no timing or RSS claim."""

    def __init__(self, monkeypatch, raw_values):
        self.active = None
        self.encodes = []
        self.binds = []
        self.decoded_bytes = 0
        self.vm_steps = {"roles": 0, "bounds": 0}
        dumps, loads = json.dumps, json.loads

        def count_dumps(value, *args, **kwargs):
            encoded = dumps(value, *args, **kwargs)
            if self.active:
                self.encodes.append((self.active, encoded))
            return encoded

        def count_loads(value, *args, **kwargs):
            if isinstance(value, str) and value in raw_values:
                self.decoded_bytes += len(value.encode())
            return loads(value, *args, **kwargs)

        monkeypatch.setattr(json, "dumps", count_dumps)
        monkeypatch.setattr(json, "loads", count_loads)
        for name, stage in [("_fetch_role_counts", "roles"), ("_fetch_message_bounds", "bounds")]:
            original = getattr(svc, name)

            async def capture(*args, _original=original, _stage=stage, **kwargs):
                assert self.active is None
                self.active = _stage
                try:
                    return await _original(*args, **kwargs)
                finally:
                    self.active = None

            monkeypatch.setattr(svc, name, capture)
        open_db = svc._open_db

        @asynccontextmanager
        async def measured_open(path):
            async with open_db(path) as db:
                execute = db.execute

                def counted_execute(sql, params=()):
                    if self.active:
                        self.binds.append((self.active, tuple(params)))
                    return execute(sql, params)

                def step():
                    if self.active:
                        self.vm_steps[self.active] += 1
                    return 0

                monkeypatch.setattr(db, "execute", counted_execute)
                await db.set_progress_handler(step, 1)
                try:
                    yield db
                finally:
                    await db.set_progress_handler(None, 0)

        monkeypatch.setattr(svc, "_open_db", measured_open)

    def cost(self, size):
        return {
            "membership_size": size,
            "statistics_json_encode_calls": len(self.encodes),
            "statistics_json_encoded_bytes": sum(len(value.encode()) for _, value in self.encodes),
            "statistics_sql_bind_bytes": sum(
                len(value.encode()) for _, params in self.binds for value in params
            ),
            "membership_json_decoded_bytes": self.decoded_bytes,
            "statistics_vm_steps": self.vm_steps,
        }


@pytest.mark.parametrize("size", [128, 4096])
async def test_single_branch_statistics_reuse_captured_json(
    store, monkeypatch, record_property, size
):
    members = [f"{index + 1:032x}" for index in range(size)]
    raw = (await _seed(store, [members]))[0]
    meter = _StatsMeter(monkeypatch, {raw})

    detail = await svc.get_session("session", message_limit=200)

    record_property("statistics_work", json.dumps(meter.cost(size)))
    branch = detail["branches"][0]
    assert branch["message_total"] == size
    assert branch["message_stats"] == {
        "message_count": size,
        "roles": {"user": size // 2, "assistant": size // 2},
    }
    assert (branch["first_message_at"], branch["last_message_at"]) == (1.0, float(size))
    assert [stage for stage, _ in meter.binds] == ["roles", "bounds"]
    assert all(params == (raw,) for _, params in meter.binds)
    assert meter.decoded_bytes == len(raw.encode())
    assert all(count > size for count in meter.vm_steps.values())
    assert len(meter.encodes) == 0, meter.cost(size)


@pytest.mark.parametrize("kind", ["escaped", "unicode", "whitespace", "numeric"])
async def test_nontrivial_collections_keep_canonical_statistics_inputs(store, monkeypatch, kind):
    if kind == "escaped":
        members = [f"m{index}" for index in range(8)]
        raw = r'["m\u0030","m1","m2","m3","m4","m5","m6","m7"]'
        assert len(raw) <= sum(len(mid) + 4 for mid in members)
    elif kind == "unicode":
        members, raw = ["é"], '["é"]'
    elif kind == "whitespace":
        members, raw = ["m0"], '[          "m0"          ]'
    else:
        members, raw = [1, True, None], "[1,true,null]"
    await _seed(store, [members], raw_by_branch=[raw])
    canonical = json.dumps(members)
    meter = _StatsMeter(monkeypatch, {raw})

    detail = await svc.get_session("session")

    assert detail["branches"][0]["message_total"] == len(members)
    assert [stage for stage, _ in meter.binds] == ["roles", "bounds"]
    assert [encoded for _, encoded in meter.encodes] == [canonical, canonical]
    assert [params for _, params in meter.binds] == [(canonical,), (canonical,)]
    if kind == "numeric":
        assert detail["message_stats"]["message_count"] == 0
        assert detail["branches"][0]["first_message_at"] is None
        assert detail["branches"][0]["last_message_at"] is None


async def test_multiple_branches_keep_separate_canonical_statistics_inputs(store, monkeypatch):
    raw = await _seed(store, [["a"], ["b"]])
    meter = _StatsMeter(monkeypatch, set(raw))

    detail = await svc.get_session("session")

    assert [branch["message_total"] for branch in detail["branches"]] == [1, 1]
    assert detail["message_stats"]["message_count"] == 2
    assert [stage for stage, _ in meter.binds] == ["roles", "bounds", "roles", "bounds"]
    assert [encoded for _, encoded in meter.encodes] == [raw[0], raw[0], raw[1], raw[1]]


async def test_duplicate_and_pruned_members_preserve_exact_statistics(store, monkeypatch):
    members = ["a", "a", "pruned", "b"]
    raw = (await _seed(store, [members], rows=[("a", "assistant", 10.0), ("b", "user", 20.0)]))[0]
    meter = _StatsMeter(monkeypatch, {raw})

    detail = await svc.get_session("session")

    branch = detail["branches"][0]
    assert branch["message_total"] == 4
    assert branch["message_stats"] == {"message_count": 3, "roles": {"assistant": 2, "user": 1}}
    assert (branch["first_message_at"], branch["last_message_at"]) == (10.0, 20.0)
    assert meter.encodes == []
    assert [params for _, params in meter.binds] == [(raw,), (raw,)]


@pytest.mark.parametrize(
    "raw", [pytest.param("[]", id="empty"), pytest.param("{broken", id="malformed")]
)
async def test_empty_and_failed_decode_do_not_run_statistics_queries(store, monkeypatch, raw):
    await _seed(store, [[]], raw_by_branch=[raw])
    meter = _StatsMeter(monkeypatch, {raw})

    detail = await svc.get_session("session")

    branch = detail["branches"][0]
    assert branch["message_total"] == 0
    assert branch["message_stats"] == {"message_count": 0, "roles": {}}
    assert (branch["first_message_at"], branch["last_message_at"]) == (None, None)
    assert meter.encodes == [] and meter.binds == []


async def test_statistics_keep_membership_captured_before_awaits(store, monkeypatch):
    raw = (
        await _seed(store, [["old"]], rows=[("old", "assistant", 11.0), ("later", "user", 77.0)])
    )[0]
    meter = _StatsMeter(monkeypatch, {raw})
    action_reader = svc._fetch_action_messages
    mutation_finished = False

    async def change_membership_after_windows(*args, **kwargs):
        nonlocal mutation_finished
        result = await action_reader(*args, **kwargs)
        async with aiosqlite.connect(str(store)) as writer:
            await writer.execute(
                "UPDATE progressions SET collection = ? WHERE id = 'branch-0-pool'",
                (json.dumps(["later"]),),
            )
            await writer.commit()
        mutation_finished = True
        return result

    monkeypatch.setattr(svc, "_fetch_action_messages", change_membership_after_windows)

    detail = await svc.get_session("session")

    assert mutation_finished
    branch = detail["branches"][0]
    assert branch["message_stats"] == {"message_count": 1, "roles": {"assistant": 1}}
    assert (branch["first_message_at"], branch["last_message_at"]) == (11.0, 11.0)
    assert [params for _, params in meter.binds] == [(raw,), (raw,)]
    async with aiosqlite.connect(str(store)) as reader:
        row = await (
            await reader.execute("SELECT collection FROM progressions WHERE id = 'branch-0-pool'")
        ).fetchone()
    assert row[0] == json.dumps(["later"])


@pytest.mark.parametrize(
    "raw",
    [pytest.param('[{"a":1,"a":2}]', id="object"), pytest.param("[[1,2]]", id="array")],
)
async def test_nested_members_keep_the_existing_sql_binding_error(store, monkeypatch, raw):
    await _seed(store, [json.loads(raw)], raw_by_branch=[raw], rows=[])
    meter = _StatsMeter(monkeypatch, {raw})

    with pytest.raises((sqlite3.InterfaceError, sqlite3.ProgrammingError)):
        await svc.get_session("session")

    assert meter.binds == [] and meter.encodes == []


async def test_lone_surrogate_member_keeps_the_existing_encoding_error(store, monkeypatch):
    raw = r'["\ud800"]'
    await _seed(store, [json.loads(raw)], raw_by_branch=[raw], rows=[])
    meter = _StatsMeter(monkeypatch, {raw})

    with pytest.raises(UnicodeEncodeError):
        await svc.get_session("session")

    assert meter.binds == [] and meter.encodes == []


@pytest.mark.asyncio
async def test_deferred_page_skips_lifetime_aggregates_and_carries_read_frontier(
    store, monkeypatch
):
    await _seed(
        store,
        [["a", "b", "a", "pruned", "c"], ["c", "b"]],
        rows=[
            ("a", "assistant", 10.0),
            ("b", "user", 20.0),
            ("c", "assistant", 30.0),
        ],
    )

    def forbidden(*args, **kwargs):
        pytest.fail("deferred page called a lifetime statistics helper")

    for name in (
        "_fetch_action_messages",
        "_fetch_action_file_paths",
        "_fetch_role_counts",
        "_fetch_message_bounds",
    ):
        monkeypatch.setattr(svc, name, forbidden)
    page = await svc.get_session("session", stats="deferred", message_limit=3)
    assert page["stats"] == {"state": "deferred", "href": "/api/sessions/session/stats"}
    assert "message_stats" not in page and "last_message_at" not in page
    first, second = page["branches"]
    assert "first_message_at" not in first and "message_stats" not in first
    assert first["frontier"] == {"progression_id": "branch-0-pool", "length": 5, "anchor": "c"}
    assert [m["id"] for m in first["messages"]] == ["a", "c"]
    assert [m["id"] for m in second["messages"]] == ["c", "b"]
    older = await svc.get_session(
        "session", stats="deferred", message_limit=3, message_cursor=page["message_next_cursor"]
    )
    assert [m["id"] for m in older["branches"][0]["messages"]] == ["a", "b"]
    assert older["branches"][1]["messages"] == []


@pytest.mark.asyncio
async def test_deferred_statistics_report_their_own_snapshot_after_an_append(store):
    await _seed(store, [["a", "missing"]], rows=[("a", "user", 10.0), ("b", "assistant", 20.0)])
    page = await svc.get_session("session", stats="deferred", message_limit=1)
    async with StateDB(store) as db:
        await db.append_to_progression("branch-0-pool", "b")
    stats = await svc.get_session_stats("session")
    assert stats["message_count"] == 2
    assert stats["message_total"] == 3
    assert stats["roles"] == {"assistant": 1, "user": 1}
    branch = stats["branches"]["branch-0"]
    assert branch["frontier"]["length"] == page["branches"][0]["frontier"]["length"] + 1
    assert branch["frontier"]["anchor"] == "b"
    assert (stats["first_message_at"], stats["last_message_at"]) == (10.0, 20.0)
    assert await svc.get_session_stats("absent") is None


async def test_exact_action_counts_outlive_samples_and_require_same_branch_responses(
    store, monkeypatch
):
    await _seed(store, [["q", "r", "q", "missing"], ["q"], ["q2", "r2"]], rows=[])
    async with StateDB(store) as db:
        messages = []
        for key in ("", "2"):
            messages.extend(
                [
                    {
                        "id": f"q{key}",
                        "created_at": 11.0,
                        "role": "action",
                        "sender": "worker",
                        "content": {
                            "function": "Write",
                            "action_response_id": f"r{key}",
                            "arguments": {"path": f"/sample/{key or 'one'}"},
                        },
                        "node_metadata": {
                            "lion_class": "lionagi.protocols.messages.action_request.ActionRequest"
                        },
                    },
                    {
                        "id": f"r{key}",
                        "created_at": 12.0,
                        "role": "action",
                        "content": {"output": "process exited with code 1."},
                        "node_metadata": {
                            "lion_class": "lionagi.protocols.messages.action_response.ActionResponse"
                        },
                    },
                ]
            )
        await db.insert_messages(messages)
    unbounded = await svc.get_session_stats("session")
    inline = (await svc.get_session("session"))["message_stats"]
    for field in ("message_count", "roles", "tool_call_count", "error_count", "files", "errors"):
        assert unbounded[field] == inline[field]
    monkeypatch.setattr(svc, "MAX_HYDRATED_ACTION_MESSAGES", 1)
    monkeypatch.setattr(svc, "MAX_ACTION_FILE_PATHS", 1)
    exact = await svc.get_session_stats("session")
    assert exact["message_total"] == 7
    assert exact["message_count"] == 6
    assert exact["tool_call_count"] == 4
    assert exact["error_count"] == 3
    assert len(exact["errors"]) == len(exact["files"]) == 1
    assert exact["bounded"] and exact["files_bounded"]
    assert exact["branches"]["branch-1"]["error_count"] == 0


_REQUEST = "lionagi.protocols.messages.action_request.ActionRequest"
_RESPONSE = "lionagi.protocols.messages.action_response.ActionResponse"
_FAILED = '{"output": "process exited with code 1."}'


def _request(response_id, path):
    return json.dumps(
        {"function": "Write", "action_response_id": response_id, "arguments": {"path": path}}
    )


# Stored texts SQLite and json.loads could read differently. Request i links to response s<i>.
_STORED_ACTIONS = [
    (_request("s0", "/plain"), _FAILED),
    ('{"function": "Write", "action_response_id": "s1", "arguments": {"path": "/nan"}, "n": NaN}', _FAILED),
    ('{"function": "Write", "action_response_id": "s2", "arguments": {"path": "/raw\ttab"}}', _FAILED),
    (r'{"function": "Write", "action_response_id": "s3", "arguments": {"path": "/s"}, "n": "\ud800"}', _FAILED),
    ('{"function": "Write", "action_response_id": "s4", "arguments": {"path": "/nul"}}\x00{}', _FAILED),
    (
        r'{"function": "Write", "action_response_id": "s5", "arguments": {"path": "/a\u0000b"}}',
        r'{"output": "tail\u0000\nprocess exited with code 2."}',
    ),
    ('["Write"]', None),
    ('{"function": 5, "action_response_id": "s7", "arguments": {"path": "/number"}}', _FAILED),
    ('{"function": "Write", "action_response_id": "s8", "arguments": {"file_path": 0, "path": "/zero"}}', _FAILED),
    ('{"function": "Write", "action_response_id": "s9", "arguments": ["/list"]}', _FAILED),
    ('{"function": "Write",', None),
    ('{"function": null, "action_response_id": "s11", "arguments": {"path": "/null"}}', '{"output": null}'),
    (
        r'{"function": "Wr\u0069te", "action_response_id": "s12", "arguments": {"path": "/caf\u00e9\/x"}}',
        r'{"output": "process exited with code \u0033."}',
    ),
    (_request("s13", "/r-missing"), '{"other": 1}'),
    (_request("s14", "/r-number"), '{"output": 1}'),
    (_request("s15", "/r-object"), '{"output": {"exit": 1}}'),
    (_request("s16", "/r-nan"), '{"output": "process exited with code 1.", "n": NaN}'),
    (_request("s17", "/r-tab"), '{"output": "process exited\twith code 1."}'),
    (_request("s18", "/r-nul"), '{"output": "ok"}\x00' + _FAILED),
    (_request("s19", "/r-string"), '"process exited with code 1."'),
    (_request("s20", "/r-invalid"), '{"output":'),
    (_request("s21", "/r-surrogate"), r'{"output": "process exited with code 1.", "n": "\udc00"}'),
    (
        r'{"fu\u006ection": "Write", "action_response_id": "s22", "arguments": {"pa\u0074h": "/escaped-key"}}',
        r'{"out\u0070ut": "process exited with code 4."}',
    ),
]  # fmt: skip


async def _seed_stored_actions(path, actions):
    """One branch holding each request and its response, with the stored text written as given."""
    members, messages, stored = [], [], []
    for index, (request, response) in enumerate(actions):
        pairs = [(f"q{index}", _REQUEST, request)]
        if response is not None:
            pairs.append((f"s{index}", _RESPONSE, response))
        for mid, lion_class, text in pairs:
            members.append(mid)
            stored.append((text, mid))
            messages.append(
                {
                    "id": mid,
                    "created_at": float(len(messages) + 1),
                    "role": "action",
                    "sender": "worker",
                    "content": {"text": "placeholder"},
                    "node_metadata": {"lion_class": lion_class},
                }
            )
    await _seed(path, [members], rows=[])
    async with StateDB(path) as db:
        await db.insert_messages(messages)
    async with aiosqlite.connect(str(path)) as writer:
        await writer.executemany("UPDATE messages SET content = ? WHERE id = ?", stored)
        await writer.commit()


async def _decoded_in_python(path):
    """What each request reads as when its stored text and its response's are decoded by json.loads."""
    async with aiosqlite.connect(str(path)) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """WITH members AS MATERIALIZED (
                   SELECT j.key AS position, j.value AS member
                   FROM progressions p, json_each(p.collection) j WHERE p.id = 'branch-0-pool'
               )
               SELECT q.content, q.sender, q.created_at, r.content AS response
               FROM members i JOIN messages q ON q.id = i.member
               JOIN message_types qt ON qt.type_id = q.lion_class AND qt.lion_class = ?
               LEFT JOIN messages r ON r.id = CASE WHEN json_valid(q.content)
                   THEN json_extract(q.content, '$.action_response_id') END
               ORDER BY i.position""",
            (_REQUEST,),
        ) as cursor:
            rows = await cursor.fetchall()
    return [
        svc._action_details(
            svc._parse_json_col(row["content"]),
            svc._parse_json_col(row["response"]),
            sender=row["sender"],
            timestamp=row["created_at"],
        )
        for row in rows
    ]


async def test_projected_action_fields_match_a_full_python_decode(store):
    await _seed_stored_actions(store, _STORED_ACTIONS)
    decoded = await _decoded_in_python(store)
    errors = [error for _, error in decoded if error is not None]
    files = sorted({path for path, _ in decoded if path})
    assert len(decoded) == len(_STORED_ACTIONS)
    assert len(errors) >= 5 and len(files) >= 5
    async with aiosqlite.connect(str(store)) as db:
        async with db.execute(
            svc._ACTION_SCAN_SQL,
            {
                "progression": "branch-0-pool",
                "request_class": _REQUEST,
                "request_short": "ActionRequest",
                "response_class": _RESPONSE,
                "response_short": "ActionResponse",
                "unescaped_control": svc._UNESCAPED_CONTROL_GLOB,
            },
        ) as cursor:
            shapes = {shape for row in await cursor.fetchall() for shape in row[4:6]}
    # Both paths are exercised: fields selected by SQL and whole texts decoded in Python.
    assert {"projected", "raw", "empty"} <= shapes

    stats = await svc.get_session_stats("session")

    assert stats["tool_call_count"] == len(decoded)
    assert stats["error_count"] == len(errors)
    assert stats["errors"] == errors
    assert stats["files"] == files


async def test_an_unknown_statistics_mode_is_refused(store):
    await _seed(store, [["a"]])
    with pytest.raises(ValueError, match="stats must be"):
        await svc.get_session("session", stats="lifetime")


async def test_bounded_error_samples_follow_progression_order(store, monkeypatch):
    await _seed_stored_actions(
        store,
        [
            (_request(f"s{index}", f"/order/{index}"), f'{{"output": "process exited with code {index + 1}."}}')
            for index in range(4)
        ],
    )  # fmt: skip
    open_db = svc._open_db

    @asynccontextmanager
    async def reversed_scans(path):
        async with open_db(path) as db:
            # SQLite then reads any scan without an ORDER BY in the opposite order.
            await db.execute("PRAGMA reverse_unordered_selects = ON")
            yield db

    monkeypatch.setattr(svc, "_open_db", reversed_scans)
    monkeypatch.setattr(svc, "MAX_HYDRATED_ACTION_MESSAGES", 2)

    stats = await svc.get_session_stats("session")

    assert stats["error_count"] == 4 and stats["bounded"]
    assert [error["output"] for error in stats["errors"]] == [
        "process exited with code 1.",
        "process exited with code 2.",
    ]


async def test_only_a_malformed_collection_reads_as_empty(store, monkeypatch):
    await _seed(store, [["a"]], raw_by_branch=["{broken"])

    page = await svc.get_session("session", stats="deferred", message_limit=5)
    stats = await svc.get_session_stats("session")

    branch = page["branches"][0]
    assert branch["frontier"] == {"progression_id": "branch-0-pool", "length": 0, "anchor": None}
    assert branch["messages"] == []
    assert (stats["message_total"], stats["tool_call_count"]) == (0, 0)

    async with aiosqlite.connect(str(store)) as writer:
        await writer.execute(
            "UPDATE progressions SET collection = ? WHERE id = 'branch-0-pool'", ('["a"]',)
        )
        await writer.commit()
    execute = aiosqlite.Connection.execute

    def failing(db, sql, *args, **kwargs):
        # A storage error whose text mentions malformed data, on a collection that is valid.
        if "json_array_length(collection)" in sql:
            raise sqlite3.OperationalError("database disk image is malformed")
        return execute(db, sql, *args, **kwargs)

    monkeypatch.setattr(aiosqlite.Connection, "execute", failing)
    with pytest.raises(sqlite3.OperationalError, match="disk image is malformed"):
        await svc.get_session("session", stats="deferred")


async def test_deferred_window_keeps_the_snapshot_open_through_hydration(store, monkeypatch):
    await _seed(store, [["a", "b", "c"]])
    fetch = svc._fetch_messages_by_ids

    async def append_after_window(db, ids, **kwargs):
        async with StateDB(store) as writer:
            await writer.append_to_progression("branch-0-pool", "new")
        return await fetch(db, ids, **kwargs)

    monkeypatch.setattr(svc, "_fetch_messages_by_ids", append_after_window)
    page = await svc.get_session("session", stats="deferred", message_limit=2)
    assert page["branches"][0]["frontier"] == {
        "progression_id": "branch-0-pool",
        "length": 3,
        "anchor": "c",
    }
    assert [m["id"] for m in page["branches"][0]["messages"]] == ["b", "c"]
    assert (await svc.get_session_stats("session"))["branches"]["branch-0"]["frontier"][
        "length"
    ] == 4


async def test_deferred_and_inline_accept_each_others_cursor_format(store):
    await _seed(store, [["a", "b", "c", "d"]])
    for first, second in (("inline", "deferred"), ("deferred", "inline")):
        page = await svc.get_session("session", stats=first, message_limit=2)
        older = await svc.get_session(
            "session", stats=second, message_limit=2, message_cursor=page["message_next_cursor"]
        )
        assert [m["id"] for m in older["branches"][0]["messages"]] == ["a", "b"]


async def test_deferred_honors_positions_if_sqlite_yields_an_unordered_window(store, monkeypatch):
    await _seed(store, [["a", "b", "c", "d"]])
    fallback = False
    execute = aiosqlite.Connection.execute

    def reordered(db, sql, *args, **kwargs):
        nonlocal fallback
        if "SELECT j.key, j.value" in sql:
            # An alternative eligible plan enumerates rows in reverse. Never use an
            # unchecked OFFSET result as an occurrence anchor.
            sql = sql.replace("LIMIT ? OFFSET ?", "ORDER BY j.key DESC LIMIT ? OFFSET ?")
        elif "SELECT j.value" in sql and "j.key >= ?" in sql:
            fallback = True
        return execute(db, sql, *args, **kwargs)

    monkeypatch.setattr(aiosqlite.Connection, "execute", reordered)
    page = await svc.get_session("session", stats="deferred", message_limit=2)
    assert fallback
    assert [m["id"] for m in page["branches"][0]["messages"]] == ["c", "d"]


# The detail fields a deferred response leaves to /stats (ADR-0144 D1 and D3).
_STATISTICS_FIELDS = frozenset(
    {
        "message_stats",
        "first_message_at",
        "last_message_at",
        "tool_call_count",
        "error_count",
        "errors",
        "files",
    }
)


async def test_each_statistics_mode_pins_its_detail_field_set(store):
    await _seed(store, [["a", "b", "pruned"], ["b"]])

    inline = await svc.get_session("session")
    deferred = await svc.get_session("session", stats="deferred")

    assert "stats" not in inline
    assert {"message_stats", "last_message_at"} <= inline.keys()
    assert {"tool_call_count", "error_count", "errors", "files"} <= inline["message_stats"].keys()
    for branch in inline["branches"]:
        assert {"message_stats", "first_message_at", "last_message_at"} <= branch.keys()
    assert deferred["stats"] == {"state": "deferred", "href": "/api/sessions/session/stats"}
    for level in (deferred, *deferred["branches"]):
        assert not _STATISTICS_FIELDS & level.keys(), sorted(_STATISTICS_FIELDS & level.keys())
    # Apart from the statistics fields, both modes describe the session the same way.
    assert inline.keys() - _STATISTICS_FIELDS == deferred.keys() - {"stats"}


@pytest.mark.parametrize(
    ("token", "headers"),
    [
        pytest.param("test-only-token", {}, id="no-bearer"),
        pytest.param("test-only-token", {"Authorization": "Bearer wrong"}, id="wrong-bearer"),
        pytest.param(None, {"Origin": "https://elsewhere.example"}, id="foreign-origin"),
    ],
)
async def test_statistics_refuse_every_caller_the_detail_route_refuses(
    store, monkeypatch, token, headers
):
    import httpx

    from lionagi_studio.app import app

    await _seed(store, [["a"]])
    if token is None:
        monkeypatch.delenv("LIONAGI_STUDIO_AUTH_TOKEN", raising=False)
    else:
        monkeypatch.setenv("LIONAGI_STUDIO_AUTH_TOKEN", token)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8765") as client:
        for session_id in ("session", "absent"):
            detail = await client.get(
                f"/api/sessions/{session_id}", params={"stats": "deferred"}, headers=headers
            )
            stats = await client.get(f"/api/sessions/{session_id}/stats", headers=headers)
            assert detail.status_code == 401, detail.text
            assert (stats.status_code, stats.json()) == (detail.status_code, detail.json())
        if token is not None:
            # The same client with the bearer is admitted to both, and to neither for a
            # session that does not exist.
            admitted = {"Authorization": f"Bearer {token}"}
            page = await client.get(
                "/api/sessions/session", params={"stats": "deferred"}, headers=admitted
            )
            assert page.status_code == 200, page.text
            assert (
                await client.get(page.json()["stats"]["href"], headers=admitted)
            ).status_code == 200
            for path in ("/api/sessions/absent", "/api/sessions/absent/stats"):
                assert (await client.get(path, headers=admitted)).status_code == 404


_STATISTICS_HELPERS = (
    "_fetch_action_messages",
    "_fetch_action_file_paths",
    "_fetch_role_counts",
    "_fetch_message_bounds",
)


@contextmanager
def _detail_work_meter(raw):
    """Count what one detail request asks of the store; every patch is undone on exit.

    `rows_returned` is every row a statement hands to Python, so it covers each table row the
    request reads by key. `vm_steps` counts SQLite virtual machine instructions, which includes
    every JSON entry `json_each` visits. No timing is taken while this meter is installed.
    """
    work = {
        "rows_returned": 0,
        "statements": 0,
        "vm_steps": 0,
        "hydrated_ids": [],
        "statistics_helper_calls": 0,
        "collection_bytes": len(raw.encode()),
        "collection_bytes_decoded_in_python": 0,
    }
    undo = []

    def patch(owner, name, value):
        undo.append((owner, name, getattr(owner, name)))
        setattr(owner, name, value)

    for name in ("fetchone", "fetchmany", "fetchall"):
        fetch = getattr(aiosqlite.Cursor, name)

        async def counted_fetch(self, *args, _fetch=fetch, **kwargs):
            result = await _fetch(self, *args, **kwargs)
            if isinstance(result, list):
                work["rows_returned"] += len(result)
            elif result is not None:
                work["rows_returned"] += 1
            return result

        patch(aiosqlite.Cursor, name, counted_fetch)

    execute = aiosqlite.Connection.execute

    def counted_execute(self, *args, **kwargs):
        work["statements"] += 1
        return execute(self, *args, **kwargs)

    patch(aiosqlite.Connection, "execute", counted_execute)
    open_db = svc._open_db

    @asynccontextmanager
    async def measured_open(path):
        async with open_db(path) as db:

            def step():
                work["vm_steps"] += 1
                return 0

            await db.set_progress_handler(step, 1)
            try:
                yield db
            finally:
                await db.set_progress_handler(None, 0)

    patch(svc, "_open_db", measured_open)
    hydrate = svc._fetch_messages_by_ids

    async def measured_hydrate(db, msg_ids, **kwargs):
        work["hydrated_ids"].append(len(msg_ids))
        return await hydrate(db, msg_ids, **kwargs)

    patch(svc, "_fetch_messages_by_ids", measured_hydrate)
    for name in _STATISTICS_HELPERS:
        helper = getattr(svc, name)

        async def counted_helper(*args, _helper=helper, **kwargs):
            work["statistics_helper_calls"] += 1
            return await _helper(*args, **kwargs)

        patch(svc, name, counted_helper)
    loads = json.loads

    def counted_loads(value, *args, **kwargs):
        if isinstance(value, str) and value == raw:
            work["collection_bytes_decoded_in_python"] += len(value.encode())
        return loads(value, *args, **kwargs)

    patch(json, "loads", counted_loads)
    try:
        yield work
    finally:
        for owner, name, value in reversed(undo):
            setattr(owner, name, value)


async def _fastest_details(rounds, most):
    """Best timing of a deferred and of an inline detail, the two interleaved.

    `rounds` of each are taken, and up to `most` while the deferred one is behind. A loaded machine
    can delay every one of a few rounds; a request that is slower stays behind in all of them.
    """
    shapes = {"deferred": {"stats": "deferred"}, "inline": {}}
    best = dict.fromkeys(shapes, float("inf"))
    taken = 0
    while taken < rounds or (best["deferred"] > best["inline"] and taken < most):
        for label, options in shapes.items():
            started = time.perf_counter()
            await svc.get_session("session", message_limit=200, **options)
            best[label] = min(best[label], time.perf_counter() - started)
        taken += 1
    return best


async def test_deferred_detail_work_stays_flat_from_1k_to_100k(
    tmp_path, monkeypatch, record_property
):
    """ADR-0144 D5: the gating lines, each able to fail the change.

    On one-branch fixtures of 1k, 10k and 100k messages with `message_limit=200`, a deferred detail
    returns the same number of rows to Python and holds no more Python memory at 100k than at 1k,
    and it is not slower than an inline detail of the same session at any size. JSON entries
    visited and collection bytes grow with history until ADR-0117's membership is the reader
    authority; they are reported beside the gated numbers, never gated here.
    """
    report = {}
    for size in (1_000, 10_000, 100_000):
        path = tmp_path / str(size) / "state.db"
        path.parent.mkdir()
        monkeypatch.setattr(state_db_mod, "DEFAULT_DB_PATH", path)
        monkeypatch.setattr(svc, "store_path", lambda path=path: str(path))
        members = [f"{index:032x}" for index in range(size)]
        raw = json.dumps(members, separators=(",", ":"))
        await _seed(path, [members], raw_by_branch=[raw])

        with _detail_work_meter(raw) as work:
            # Traced from inside the meter, so only the request's own allocations count.
            tracemalloc.start()
            try:
                page = await svc.get_session("session", stats="deferred", message_limit=200)
                peak = tracemalloc.get_traced_memory()[1]
            finally:
                tracemalloc.stop()
        branch = page["branches"][0]
        assert branch["message_total"] == size
        assert [message["id"] for message in branch["messages"]] == members[-200:]
        assert work["hydrated_ids"] == [200]
        assert work["statistics_helper_calls"] == 0
        assert work["collection_bytes_decoded_in_python"] == 0

        with _detail_work_meter(raw) as inline_work:
            await svc.get_session("session", message_limit=200)

        elapsed = await _fastest_details(5, most=40)
        report[size] = {
            **work,
            "inline_vm_steps": inline_work["vm_steps"],
            "python_peak_bytes": peak,
            "deferred_seconds": elapsed["deferred"],
            "inline_seconds": elapsed["inline"],
            "process_peak_rss": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
        }
    record_property("deferred_detail_scale", json.dumps(report))

    small, large = report[1_000], report[100_000]
    assert large["rows_returned"] == small["rows_returned"], report
    assert large["python_peak_bytes"] <= small["python_peak_bytes"] + 256 * 1024, report
    for size, measured in report.items():
        # The database's own count of the work first: no other load on the machine changes it.
        assert measured["vm_steps"] < measured["inline_vm_steps"], (size, report)
        assert measured["deferred_seconds"] <= measured["inline_seconds"], (size, report)
