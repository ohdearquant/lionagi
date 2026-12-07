# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Sending one item event through the run's own exec adapter (ADR-0069 Amendment 6 H8).

Each attempt runs the adapter with the event's payload on stdin, and a ``--notify`` adapter
also gets the event's id, status and payload in its environment and its status in argv. A
failed attempt is tried again after one second, then four, under the same id, and the last
attempt's reason and exit code are what a failed delivery records.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from lionhub.serve.cli.orchestrate import _item_notify
from lionhub.serve.cli.orchestrate._item_notify import (
    ITEM_DELIVERY_ATTEMPTS,
    ITEM_DELIVERY_PAUSES,
    ITEM_DELIVERY_WAIT_SECONDS,
    ItemSender,
)
from lionhub.state.lifecycle import notify_settings
from lionhub.state.lifecycle.callbacks import HANDLER_BUDGET_SECONDS
from lionhub.state.lifecycle.notify_settings import ResolvedNotifyHandler

# Leaves a pid-<pid> file beside its log, logs each call it gets, as one JSON line, and exits 7
# for its first *fail* calls; a negative *fail* sleeps past any budget.
_ADAPTER = """
import json, os, sys, time
from pathlib import Path
log, fail = Path(sys.argv[1]), int(sys.argv[2])
(log.parent / f"pid-{os.getpid()}").write_text("")
if fail < 0:
    time.sleep(60)
keys = ("LIONAGI_NOTIFY_EVENT_ID", "LIONAGI_NOTIFY_STATUS", "LIONAGI_NOTIFY_PAYLOAD",
        "LIONAGI_NOTIFY_INVOCATION_ID")
record = {"argv": sys.argv[3:], "stdin": sys.stdin.read(),
          "env": {key: os.environ.get(key) for key in keys}}
before = len(log.read_text().splitlines()) if log.exists() else 0
with log.open("a") as handle:
    handle.write(json.dumps(record) + "\\n")
sys.exit(7 if before < fail else 0)
"""

_EVENT = {
    "event_id": "item:run-1:F/a:1",
    "scope": "F/a",
    "execution": 1,
    "payload": {
        "status": "failed",
        "reason_code": "failed",
        "run_id": "run-1",
        "item": {"scope": "F/a", "item": "a", "execution": 1, "event_id": "item:run-1:F/a:1"},
    },
}


def adapter(tmp_path: Path, fail: int = 0) -> tuple[tuple[str, ...], Path]:
    """An exec adapter's argv, its status placeholder last, and the log it writes."""
    script = tmp_path / "adapter.py"
    script.write_text(_ADAPTER)
    log = tmp_path / "calls.jsonl"
    return (sys.executable, str(script), str(log), str(fail), "{status}"), log


def calls(log: Path) -> list[dict]:
    return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


@pytest.fixture
def pauses(monkeypatch) -> list[float]:
    """The pauses a send takes, recorded and not waited out."""
    taken: list[float] = []

    async def pause(seconds: float) -> None:
        taken.append(seconds)

    monkeypatch.setattr(_item_notify, "_sleep", pause)
    return taken


def test_the_wait_for_item_events_is_every_attempts_budget_and_both_pauses():
    assert (ITEM_DELIVERY_ATTEMPTS, ITEM_DELIVERY_PAUSES) == (3, (1.0, 4.0))
    assert ITEM_DELIVERY_WAIT_SECONDS == 3 * HANDLER_BUDGET_SECONDS + 1.0 + 4.0 == 35.0


def test_an_exec_adapter_sends_item_events_and_a_python_adapter_does_not():
    assert ItemSender(ResolvedNotifyHandler(argv=("notify",))).sends is True
    assert ItemSender(ResolvedNotifyHandler(python_ref="adapters:notify")).sends is False


@pytest.mark.asyncio
async def test_a_notify_adapter_gets_the_event_on_stdin_and_its_id_in_its_environment(
    tmp_path, pauses
):
    argv, log = adapter(tmp_path)
    sender = ItemSender(ResolvedNotifyHandler(argv=argv), legacy=True, invocation_id="inv-1")

    delivery = await sender.send(_EVENT)

    assert delivery == {"state": "delivered", "attempts": 1}
    assert pauses == []
    [call] = calls(log)
    assert call["argv"] == ["failed"]
    assert json.loads(call["stdin"]) == _EVENT["payload"]
    assert call["env"] == {
        "LIONAGI_NOTIFY_EVENT_ID": "item:run-1:F/a:1",
        "LIONAGI_NOTIFY_STATUS": "failed",
        "LIONAGI_NOTIFY_PAYLOAD": json.dumps(_EVENT["payload"]),
        "LIONAGI_NOTIFY_INVOCATION_ID": "inv-1",
    }


@pytest.mark.asyncio
async def test_a_settings_adapter_gets_the_event_on_stdin_only(tmp_path, pauses):
    argv, log = adapter(tmp_path)

    delivery = await ItemSender(ResolvedNotifyHandler(argv=argv)).send(_EVENT)

    assert delivery == {"state": "delivered", "attempts": 1}
    [call] = calls(log)
    assert call["argv"] == ["{status}"]
    assert json.loads(call["stdin"])["item"]["event_id"] == "item:run-1:F/a:1"
    assert set(call["env"].values()) == {None}


@pytest.mark.asyncio
async def test_a_failed_attempt_is_tried_again_after_one_then_four_seconds_under_the_same_id(
    tmp_path, pauses
):
    argv, log = adapter(tmp_path, fail=2)

    delivery = await ItemSender(ResolvedNotifyHandler(argv=argv), legacy=True).send(_EVENT)

    assert delivery == {"state": "delivered", "attempts": 3}
    assert pauses == [1.0, 4.0]
    sent = calls(log)
    assert [call["env"]["LIONAGI_NOTIFY_EVENT_ID"] for call in sent] == ["item:run-1:F/a:1"] * 3
    assert {call["stdin"] for call in sent} == {json.dumps(_EVENT["payload"])}


@pytest.mark.asyncio
async def test_an_adapter_failing_every_attempt_records_the_last_reason_and_exit_code(
    tmp_path, pauses
):
    argv, log = adapter(tmp_path, fail=99)

    delivery = await ItemSender(ResolvedNotifyHandler(argv=argv)).send(_EVENT)

    assert delivery == {
        "state": "failed",
        "attempts": 3,
        "reason": "exec_adapter_nonzero_exit",
        "exit_code": 7,
    }
    assert (len(calls(log)), pauses) == (3, [1.0, 4.0])


@pytest.mark.asyncio
async def test_an_adapter_past_its_budget_fails_the_attempt_as_timed_out(
    tmp_path, monkeypatch, pauses
):
    monkeypatch.setattr(notify_settings, "HANDLER_BUDGET_SECONDS", 0.5)
    argv, _ = adapter(tmp_path, fail=-1)

    delivery = await ItemSender(ResolvedNotifyHandler(argv=argv)).send(_EVENT)

    assert delivery == {
        "state": "failed",
        "attempts": 3,
        "reason": "exec_adapter_timeout",
        "exit_code": None,
    }


@pytest.mark.asyncio
async def test_an_adapter_that_cannot_start_fails_the_attempt_as_not_launched(tmp_path, pauses):
    sender = ItemSender(ResolvedNotifyHandler(argv=(str(tmp_path / "missing"),)))

    delivery = await sender.send(_EVENT)

    assert delivery == {
        "state": "failed",
        "attempts": 3,
        "reason": "exec_adapter_launch_failed",
        "exit_code": None,
    }
    assert pauses == [1.0, 4.0]
