# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Request-level attention sampling, source completeness and app-local retention."""

import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi import HTTPException
from lionhub_tests.orchestration._test_support_state_store import _configure, _seed

from lionagi.ln.concurrency import Event, create_task_group, sleep
from lionagi_studio.app import create_app
from lionagi_studio.services import attention_board, shows

pytestmark = pytest.mark.asyncio
_URL = "/api/attention/"
_OPTIONAL = ("schedules", "gated_plays", "dispositions")


def _client():
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(), raise_app_exceptions=False),
        base_url="http://127.0.0.1:8765",
        headers={"Authorization": "Bearer board-fixture"},
    )


@pytest.fixture(autouse=True)
def _token(monkeypatch):
    monkeypatch.setenv("LIONAGI_STUDIO_AUTH_TOKEN", "board-fixture")


@pytest.fixture(autouse=True)
def _read_every_request(monkeypatch):
    # These tests read every source on each request. The gated-plays window
    # has its own tests at the end of this module, which set it back.
    monkeypatch.setattr(attention_board, "_GATED_PLAYS_FRESH_SEC", 0.0)


@pytest.fixture
def readers(monkeypatch):
    ports = {}
    for name in ("runs", "invocations", *_OPTIONAL):
        reader = AsyncMock(return_value={} if name == "dispositions" else [])
        monkeypatch.setattr(attention_board, f"list_{name}", reader)
        ports[name] = reader
    return ports


@pytest.fixture
def clock(monkeypatch):
    now = Mock(return_value=100.25)
    monkeypatch.setattr(
        attention_board, "time", SimpleNamespace(time=now, monotonic=time.monotonic)
    )
    return now


async def _board(client, **params):
    response = await client.get(_URL, params=params)
    assert response.status_code == 200, response.text
    return response.json()


def _schedule(n, failures=3):
    return {"id": str(n), "name": "daily", "enabled": True, "consecutive_failures": failures}


def _play(n):
    return {"id": f"play:review:{n}", "topic": "review", "play_name": str(n)}


def _hold(item, expires_at=None):
    return {"item_id": item, "state": "snoozed", "expires_at": expires_at}


async def test_board_and_existing_read_routes_agree_on_an_absent_store_and_disk_gate(
    tmp_path, monkeypatch
):
    db_path = tmp_path / "missing.db"
    _configure(monkeypatch, default=db_path, url=None)
    monkeypatch.setattr(shows, "SHOWS_ROOT", tmp_path / "shows")
    async with _client() as client:
        empty = await _board(client, include_board="true")
        assert empty["system_empty"] and empty["unacknowledged_count"] == 0
        assert {s["state"] for s in empty["sources"].values()} == {"fresh"}
        for route, key in (
            ("/api/runs/?per_page=200", "runs"),
            ("/api/invocations/?limit=100", "invocations"),
        ):
            response = await client.get(route)
            assert response.status_code == 200
            assert empty[key] == response.json()[key] == []

        directory = tmp_path / "shows" / "review" / "play-001"
        directory.mkdir(parents=True)
        (directory / "_meta.json").write_text('{"status": "gated"}')
        (directory / "_verdict.json").write_text(
            '{"gate_passed": false, "feedback": "please review"}'
        )
        response = await client.get("/api/shows/gated-plays")
        assert response.status_code == 200
        [play] = response.json()
        board = await _board(client)
        [item] = board["active"]
        assert (item["id"], item["reason_summary"]) == (play["id"], play["feedback"])
        assert board["unacknowledged_count"] == 1 and not board["system_empty"]
        assert board.get("runs") is None and board.get("invocations") is None
    assert not db_path.exists()


async def test_board_keeps_unreadable_play_visible_without_a_gate_status(readers):
    unreadable, readable = _play(1), _play(2)
    readers["gated_plays"].return_value = [
        {**unreadable, "live_state": "unavailable", "status": None},
        {**readable, "live_state": "ok", "status": "gate_failed"},
    ]
    async with _client() as client:
        board = await _board(client)
    assert [(row["id"], row["reason"], row["status"]) for row in board["active"]] == [
        (unreadable["id"], "unavailable", None),
        (readable["id"], "gated", "gate_failed"),
    ]
    assert board["unacknowledged_count"] == 2
    assert board["discharged"] == []


@pytest.mark.parametrize(
    ("play_state", "counted"),
    [
        ({"live_state": "unavailable", "status": None}, 0),
        ({"live_state": "ok", "status": "gate_failed"}, 1),
    ],
    ids=["still-unreadable", "readable-gate-again"],
)
async def test_board_scopes_an_unreadable_acknowledgement_to_that_state(
    readers, play_state, counted
):
    play = _play(1)
    readers["gated_plays"].return_value = [{**play, **play_state}]
    readers["dispositions"].return_value = {
        play["id"]: {
            "item_id": play["id"],
            "state": "acknowledged",
            "source_status": "unavailable",
            "revision": 1,
            "expires_at": None,
        }
    }
    async with _client() as client:
        board = await _board(client)
    assert board["unacknowledged_count"] == counted
    if counted:
        [row] = board["active"]
        assert (row["id"], row["reason"], "disposition" in row) == (play["id"], "gated", False)
        assert board["discharged"] == []
    else:
        [row] = board["discharged"]
        assert (row["id"], row["reason"]) == (play["id"], "unavailable")
        assert board["active"] == []


async def test_board_reads_a_present_store_through_the_real_readers(tmp_path, monkeypatch):
    db_path = tmp_path / "state.db"
    _configure(monkeypatch, default=db_path, url=None)
    monkeypatch.setattr(shows, "SHOWS_ROOT", tmp_path / "shows")
    [run_id] = await _seed(db_path, "attention-real-readers")
    async with _client() as client:
        board = await _board(client, include_board="true")
    assert {name: s["state"] for name, s in board["sources"].items()} == {
        name: "fresh" for name in ("runs", "invocations", *_OPTIONAL)
    }
    assert [row["id"] for row in board["runs"]] == [run_id]
    assert board["invocations"] == [] and board["unacknowledged_count"] == 0
    assert board["system_empty"] is False


@pytest.mark.parametrize(
    ("name", "failure", "error_class"),
    [
        ("schedules", TimeoutError, "timeout"),
        ("gated_plays", OSError, "unavailable"),
        ("dispositions", RuntimeError, "read_failed"),
    ],
)
async def test_optional_sample_is_independent_and_local_to_the_app(
    name, failure, error_class, readers, clock
):
    readers["runs"].return_value = [{"id": "r", "status": "failed", "ended_at": 100}]
    readers["schedules"].return_value = [_schedule(1)]
    readers["gated_plays"].return_value = [_play(1)]
    readers["dispositions"].return_value = {"run:r": _hold("run:r")}
    async with _client() as first, _client() as second:
        fresh = await _board(first, include_board="true")
        assert fresh["runs"] == readers["runs"].return_value and fresh["invocations"] == []
        assert {v["state"] for v in fresh["sources"].values()} == {"fresh"}
        assert [r["id"] for r in fresh["discharged"]] == ["run:r"]
        clock.return_value = 101.25
        readers[name].side_effect = failure("internal fixture diagnostic")
        stale = await _board(first)
        assert stale["sources"][name] == {
            "state": "stale",
            "sampled_at": 100.25,
            "error_class": error_class,
            "truncated": False,
        }
        assert all(
            v["state"] == "fresh" and v["sampled_at"] == 101.25
            for key, v in stale["sources"].items()
            if key != name
        )
        assert stale["active"] == fresh["active"] and stale["discharged"] == fresh["discharged"]
        assert fresh["unacknowledged_count"] == 2
        assert stale["unacknowledged_count"] is None and not stale["system_empty"]

        cold = await _board(second)
        assert cold["sources"][name] == {
            "state": "never_loaded",
            "sampled_at": None,
            "error_class": error_class,
            "truncated": False,
        }
        assert cold["unacknowledged_count"] is None and not cold["system_empty"]
        active_ids = {r["id"] for r in cold["active"]}
        expected = {"sched:1", "play:review:1"}
        if name == "dispositions":
            expected.add("run:r")
        else:
            expected.remove("sched:1" if name == "schedules" else "play:review:1")
        assert active_ids == expected

        readers[name].side_effect = None
        readers[name].return_value = {} if name == "dispositions" else []
        resumed = await _board(first)
        assert resumed["sources"][name]["state"] == "fresh"
        assert resumed["sources"][name]["error_class"] is None
        assert {r["id"] for r in resumed["active"]} == expected
        assert resumed["unacknowledged_count"] == len(expected)


async def test_stale_disposition_reopens_at_its_recorded_fractional_expiry(readers, clock):
    readers["runs"].return_value = [{"id": "held", "status": "failed", "ended_at": 100}]
    readers["dispositions"].return_value = {"run:held": _hold("run:held", expires_at=105.5)}
    async with _client() as client:
        first = await _board(client)
        readers["dispositions"].assert_awaited_once_with(now=100.25, limit=4097)
        assert [r["id"] for r in first["discharged"]] == ["run:held"]
        readers["dispositions"].side_effect = OSError()
        clock.return_value = 105.499
        before = await _board(client)
        assert before["active"] == [] and before["discharged"] == first["discharged"]
        clock.return_value = 105.5
        expired = await _board(client)
        assert expired["now"] == 105.5 and expired["sources"]["dispositions"]["state"] == "stale"
        assert expired["discharged"] == [] and expired["unacknowledged_count"] is None
        [item] = expired["active"]
        assert item["id"] == "run:held" and "disposition" not in item


async def test_stale_hold_uses_the_sample_known_at_its_response_clock(readers, clock):
    started = Event()
    resume = Event()
    readers["runs"].return_value = [{"id": "r", "status": "failed", "ended_at": 100}]
    readers["dispositions"].return_value = {"run:r": _hold("run:r", expires_at=102.25)}
    async with _client() as client:
        cached = await _board(client)
        assert [row["id"] for row in cached["discharged"]] == ["run:r"]

        async def read_dispositions(*, now, limit):
            if now == 101.25:
                started.set()
                await resume.wait()
                raise OSError("fixture reader unavailable")
            return {}

        readers["dispositions"].side_effect = read_dispositions
        earlier = []

        async def refresh_before_expiry():
            earlier.append(await _board(client))

        async with create_task_group() as group:
            clock.return_value = 101.25
            group.start_soon(refresh_before_expiry)
            await started.wait()
            clock.return_value = 103.25
            later = await _board(client)
            assert [row["id"] for row in later["active"]] == ["run:r"]
            resume.set()

    [before_expiry] = earlier
    assert before_expiry["now"] == 101.25
    assert before_expiry["sources"]["dispositions"]["sampled_at"] == 100.25
    assert [row["id"] for row in before_expiry["discharged"]] == ["run:r"]


@pytest.mark.parametrize("name", _OPTIONAL)
async def test_stale_source_leaves_an_empty_sample_unknown(name, readers, clock):
    async with _client() as client:
        good = await _board(client)
        assert good["system_empty"] and good["unacknowledged_count"] == 0
        readers[name].side_effect = OSError()
        stale = await _board(client)
    assert stale["sources"][name] == {
        "state": "stale",
        "sampled_at": 100.25,
        "error_class": "unavailable",
        "truncated": False,
    }
    assert stale["unacknowledged_count"] is None
    assert stale["system_empty"] is False


async def test_stale_hold_stays_projected_but_leaves_the_count_unknown(readers, clock):
    readers["runs"].return_value = [{"id": "r", "status": "failed", "ended_at": 100}]
    readers["dispositions"].return_value = {"run:r": _hold("run:r")}
    async with _client() as client:
        good = await _board(client)
        assert good["unacknowledged_count"] == 0
        readers["dispositions"].side_effect = RuntimeError()
        stale = await _board(client)
    assert stale["sources"]["dispositions"]["state"] == "stale"
    assert stale["discharged"] == good["discharged"] and stale["active"] == []
    assert stale["unacknowledged_count"] is None and stale["system_empty"] is False


async def test_schedule_streak_can_recur_after_a_stale_sample(readers, clock):
    async with _client() as client:
        assert (await _board(client))["system_empty"]
        readers["schedules"].side_effect = OSError()
        stale = await _board(client)
        assert stale["sources"]["schedules"]["state"] == "stale"
        readers["schedules"].side_effect = None
        for failures, expected in ((3, ["sched:1"]), (0, []), (3, ["sched:1"])):
            readers["schedules"].return_value = [_schedule(1, failures)]
            recovered = await _board(client)
            assert recovered["sources"]["schedules"]["state"] == "fresh"
            assert [row["id"] for row in recovered["active"]] == expected
            assert recovered["unacknowledged_count"] == len(expected)
            assert not recovered["system_empty"]


@pytest.mark.parametrize(
    ("source", "row"),
    [
        ("runs", {"id": "r", "status": "completed"}),
        ("invocations", {"id": "i", "skill": "review", "status": "completed"}),
    ],
)
async def test_completed_work_alone_keeps_the_system_nonempty(source, row, readers):
    readers[source].return_value = [row]
    async with _client() as client:
        board = await _board(client)
    assert board["active"] == board["discharged"] == []
    assert board["unacknowledged_count"] == 0
    assert board["system_empty"] is False


@pytest.mark.parametrize("name", ("runs", "invocations"))
@pytest.mark.parametrize(
    ("status", "response_status", "detail"),
    [(503, 503, "fixture unavailable"), (404, 424, "A required attention source is unavailable")],
    ids=["unavailable", "missing-source"],
)
async def test_required_failure_is_an_http_error_even_after_a_good_sample(
    name, status, response_status, detail, readers
):
    readers["invocations"].return_value = [{"id": "i", "skill": "review", "status": "gated"}]
    async with _client() as client:
        assert (await _board(client))["active"][0]["id"] == "inv:i"
        readers[name].side_effect = HTTPException(status_code=status, detail="fixture unavailable")
        failed = await client.get(_URL)
        assert failed.status_code == response_status and failed.json() == {"detail": detail}
        readers[name].side_effect = None
        assert (await _board(client))["sources"][name]["state"] == "fresh"


@pytest.mark.parametrize(
    ("name", "limit"), [("schedules", 100), ("gated_plays", 1024), ("dispositions", 4096)]
)
async def test_optional_fetches_one_extra_and_retains_only_the_declared_window(
    name, limit, readers, clock
):
    if name == "dispositions":
        # The final admitted and first omitted holds both have an eligible run.
        readers["runs"].return_value = [
            {"id": str(i), "status": "failed", "ended_at": 100} for i in (limit - 1, limit)
        ]
        rows = {f"run:{i}": _hold(f"run:{i}") for i in range(limit)}
    else:
        make_row = _schedule if name == "schedules" else _play
        rows = [make_row(i) for i in range(limit)]
    readers[name].return_value = rows
    async with _client() as client:
        exact = await _board(client)
        readers["runs"].assert_awaited_once_with(limit=200)
        readers["invocations"].assert_awaited_once_with(limit=100)
        readers["schedules"].assert_awaited_once_with(enabled=True, limit=101)
        readers["gated_plays"].assert_awaited_once_with(limit=1025)
        readers["dispositions"].assert_awaited_once_with(now=100.25, limit=4097)
        assert not any(source["truncated"] for source in exact["sources"].values())
        if name == "dispositions":
            assert [row["id"] for row in exact["discharged"]] == [f"run:{limit - 1}"]
            assert [row["id"] for row in exact["active"]] == [f"run:{limit}"]
            readers[name].return_value = {**rows, f"run:{limit}": _hold(f"run:{limit}")}
            assert exact["unacknowledged_count"] == 1
        else:
            assert len(exact["active"]) == exact["unacknowledged_count"] == limit
            readers[name].return_value = [*rows, make_row(limit)]

        extra = await _board(client)
        assert {key for key, v in extra["sources"].items() if v["truncated"]} == {name}
        assert extra["active"] == exact["active"] and extra["discharged"] == exact["discharged"]
        assert extra["unacknowledged_count"] is None and not extra["system_empty"]
        readers[name].side_effect = OSError()
        stale = await _board(client)
        assert stale["sources"][name]["state"] == "stale" and stale["sources"][name]["truncated"]
        assert stale["unacknowledged_count"] is None and stale["active"] == extra["active"]


async def test_recent_failure_window_retains_the_browser_integer_clock(readers, clock):
    readers["runs"].return_value = [{"id": "r", "status": "failed", "ended_at": 100}]
    readers["invocations"].return_value = [
        {"id": "i", "skill": "review", "status": "error", "ended_at": 100}
    ]
    async with _client() as client:
        clock.return_value = 86_500.75
        edge = await _board(client)
        assert edge["now"] == 86_500.75
        assert {row["id"] for row in edge["active"]} == {"run:r", "inv:i"}
        clock.return_value = 86_501.0
        assert (await _board(client))["active"] == []


@pytest.fixture
def window(monkeypatch, clock):
    monotonic = Mock(return_value=10.0)
    monkeypatch.setattr(attention_board, "_GATED_PLAYS_FRESH_SEC", 5.0)
    monkeypatch.setattr(attention_board, "time", SimpleNamespace(time=clock, monotonic=monotonic))
    return monotonic


async def test_gated_plays_are_read_once_per_window(readers, clock, window):
    readers["gated_plays"].return_value = [_play(1)]
    async with _client() as client:
        first = await _board(client)
        clock.return_value = 101.25
        window.return_value = 14.9
        reused = await _board(client)
        readers["gated_plays"].assert_awaited_once_with(limit=1025)
        assert readers["runs"].await_count == 2
        assert (
            reused["sources"]["gated_plays"]
            == first["sources"]["gated_plays"]
            == {
                "state": "fresh",
                "sampled_at": 100.25,
                "error_class": None,
                "truncated": False,
            }
        )
        assert reused["sources"]["runs"]["sampled_at"] == 101.25
        assert {row["id"] for row in reused["active"]} == {"play:review:1"}

        readers["gated_plays"].return_value = [_play(1), _play(2)]
        clock.return_value = 102.25
        window.return_value = 15.0
        expired = await _board(client)
        assert readers["gated_plays"].await_count == 2
        assert expired["sources"]["gated_plays"]["sampled_at"] == 102.25
        assert {row["id"] for row in expired["active"]} == {"play:review:1", "play:review:2"}


async def test_concurrent_requests_share_one_gated_plays_read(readers, clock, window):
    entered = 0
    all_entered = Event()
    release = Event()

    async def read_runs(*, limit):
        nonlocal entered
        entered += 1
        if entered == 3:
            all_entered.set()
        return []

    async def read_plays(*, limit):
        await release.wait()
        return [_play(1)]

    readers["runs"].side_effect = read_runs
    readers["gated_plays"].side_effect = read_plays
    boards = []
    async with _client() as client:

        async def fetch():
            boards.append(await _board(client))

        async with create_task_group() as group:
            for _ in range(3):
                group.start_soon(fetch)
            await all_entered.wait()
            # Let every request reach the gated-plays sample before the first read ends.
            await sleep(0.05)
            release.set()

    assert readers["gated_plays"].await_count == 1
    assert [board["sources"]["gated_plays"]["sampled_at"] for board in boards] == [100.25] * 3
    assert all({row["id"] for row in board["active"]} == {"play:review:1"} for board in boards)


async def test_a_failed_gated_plays_read_is_not_reused(readers, clock, window):
    readers["gated_plays"].side_effect = OSError()
    async with _client() as client:
        cold = await _board(client)
        assert cold["sources"]["gated_plays"] == {
            "state": "never_loaded",
            "sampled_at": None,
            "error_class": "unavailable",
            "truncated": False,
        }
        readers["gated_plays"].side_effect = None
        readers["gated_plays"].return_value = [_play(1)]
        clock.return_value = 101.25
        loaded = await _board(client)
        assert readers["gated_plays"].await_count == 2
        assert loaded["sources"]["gated_plays"]["sampled_at"] == 101.25

        readers["gated_plays"].side_effect = TimeoutError()
        clock.return_value = 102.25
        window.return_value = 15.0
        for _ in range(2):
            stale = await _board(client)
            assert stale["sources"]["gated_plays"] == {
                "state": "stale",
                "sampled_at": 101.25,
                "error_class": "timeout",
                "truncated": False,
            }
            assert {row["id"] for row in stale["active"]} == {"play:review:1"}
        assert readers["gated_plays"].await_count == 4
