# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""The task verbs, end to end: the real `li` subprocess against the real daemon on loopback.

The daemon application is served on a loopback port with a bearer token configured, the
production policy for a daemon that has one. The child process finds it through
``LIONAGI_STUDIO_URL`` and sends the token from its environment, as a caller on the same
machine does. Only the store is the test's own: the daemon in this process writes to a
file under the test's temporary directory.
"""

from __future__ import annotations

import asyncio
import socket
import threading
import time

import pytest

from lionhub.orchestration import spawn as _spawn
from lionhub.serve.mcp import dispatch
from lionhub.state import db as db_mod

uvicorn = pytest.importorskip("uvicorn")

TOKEN = "task-verb-test"


@pytest.fixture
def daemon(tmp_path, monkeypatch):
    from lionhub.serve.daemon.app import create_daemon_app

    monkeypatch.setattr(
        db_mod,
        "settings",
        db_mod.settings.model_copy(update={"LIONAGI_STATE_DB_URL": str(tmp_path / "state.db")}),
    )
    monkeypatch.setenv("LIONAGI_STUDIO_AUTH_TOKEN", TOKEN)
    monkeypatch.delenv("LIONAGI_STUDIO_LEG_HOST", raising=False)

    def _load(name, *, cwd=None):
        if name != "reviewer":
            raise _spawn.AgentProfileNotFoundError(name)
        return {"name": name}

    monkeypatch.setattr(_spawn, "load_agent_profile", _load)

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    server = uvicorn.Server(
        uvicorn.Config(create_daemon_app(), lifespan="off", log_level="warning")
    )
    thread = threading.Thread(target=lambda: asyncio.run(server.serve(sockets=[sock])), daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.05)
    assert server.started, "the daemon did not start on loopback"
    monkeypatch.setenv("LIONAGI_STUDIO_URL", f"http://127.0.0.1:{port}")
    try:
        yield port
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        sock.close()


def call(op: str, args: dict | None = None) -> dict:
    answer = asyncio.run(dispatch.request(ops=[{"op": op, "args": args or {}}]))
    return answer["ops"][0]


def result_of(op: str, args: dict | None = None) -> dict:
    entry = call(op, args)
    assert entry["ok"] is True, entry
    return entry["result"]["data"]


def test_task_verbs_post_read_cancel_and_retry_on_loopback(daemon):
    posted = result_of("task.post", {"handler": "profile:reviewer", "payload": "look at it"})
    assert posted["status"] == "queued"
    request_id = posted["id"]

    shown = result_of("task.show", {"id": request_id})["task"]
    assert shown["handler"] == "profile:reviewer"
    assert shown["payload"] == "look at it"
    listing = result_of("task.list", {"handler": "profile:reviewer"})
    assert [row["id"] for row in listing["tasks"]] == [request_id]

    assert result_of("task.cancel", {"id": request_id})["outcome"] == "cancelled"
    retried = result_of("task.retry", {"id": request_id})
    assert retried["retry_of"] == request_id
    assert result_of("task.show", {"id": retried["id"]})["task"]["retry_of"] == request_id


def test_task_verbs_refuse_by_kind_on_loopback(daemon):
    missing = call("task.show", {"id": "missing"})
    assert missing["ok"] is False
    assert missing["error"]["kind"] == "not_found"
    unknown = call("task.post", {"handler": "profile:nobody", "payload": "x"})
    assert unknown["ok"] is False
    assert unknown["error"]["kind"] == "invalid_input"
