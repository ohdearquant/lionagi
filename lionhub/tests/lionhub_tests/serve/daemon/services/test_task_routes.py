# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""ADR-0071 Amendment 1: ``/api/tasks`` under the daemon's bearer policy, and the ``li task``
client and machine channel that call it.

The client tests send the requests ``li task`` builds through the real application: the
``open_url`` the client calls is bridged to a test client of the daemon app, so the bearer
header, the content type, the routes and the middleware are the production ones and only the
socket is left out.
"""

from __future__ import annotations

import argparse
import io
import urllib.error

import pytest
from starlette.testclient import TestClient

from lionagi.ln import _ssrf
from lionhub.orchestration import spawn as _spawn
from lionhub.serve.cli import task as task_cli
from lionhub.serve.cli.machine import MachineError
from lionhub.serve.daemon.app import create_daemon_app
from lionhub.state import db as db_mod

TOKEN = "task-route-test"
BASE = "http://127.0.0.1:8765"
# The daemon requires a JSON media type on every write, bodyless ones included, as the
# CLI's client declares it.
AUTH = {"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"}


@pytest.fixture
def store(tmp_path, monkeypatch):
    path = tmp_path / "state.db"
    monkeypatch.setattr(
        db_mod, "settings", db_mod.settings.model_copy(update={"LIONAGI_STATE_DB_URL": str(path)})
    )
    monkeypatch.setenv("LIONAGI_STUDIO_AUTH_TOKEN", TOKEN)
    monkeypatch.setenv("LIONAGI_STUDIO_URL", BASE)
    monkeypatch.delenv("LIONAGI_STUDIO_LEG_HOST", raising=False)

    def _load(name, *, cwd=None):
        if name != "reviewer":
            raise _spawn.AgentProfileNotFoundError(name)
        return {"name": name}

    monkeypatch.setattr(_spawn, "load_agent_profile", _load)
    return path


@pytest.fixture
def client(store):
    return TestClient(create_daemon_app(), base_url=BASE)


class _Body(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


@pytest.fixture
def bridge(client, monkeypatch):
    """Route the client's ``open_url`` into the daemon app; returns the requests it sent."""
    sent: list[dict] = []

    def _open_url(request, timeout=None):
        headers = dict(request.header_items())
        sent.append({"method": request.get_method(), "url": request.full_url, "headers": headers})
        response = client.request(
            request.get_method(), request.full_url, headers=headers, content=request.data
        )
        if response.status_code >= 400:
            raise urllib.error.HTTPError(
                request.full_url,
                response.status_code,
                "refused",
                response.headers,
                io.BytesIO(response.content),
            )
        return _Body(response.content)

    monkeypatch.setattr(_ssrf, "open_url", _open_url)
    return sent


def _post(client, **body):
    return client.post("/api/tasks/", json=body, headers=AUTH)


def test_task_routes_need_the_bearer(client):
    body = {"handler": "profile:reviewer", "payload": "look"}
    assert client.post("/api/tasks/", json=body).status_code == 401
    assert client.get("/api/tasks/").status_code == 401
    wrong = {"Authorization": "Bearer not-the-token"}
    assert client.post("/api/tasks/", json=body, headers=wrong).status_code == 401
    assert client.get("/api/tasks/", headers=AUTH).json() == {"tasks": []}


def test_post_list_and_show_through_the_routes(client):
    posted = _post(client, handler="profile:reviewer", payload="look at it", submit_cwd="/w")
    assert posted.status_code == 201
    request_id = posted.json()["id"]
    assert posted.json() == {"id": request_id, "status": "queued"}

    listing = client.get("/api/tasks/", params={"handler": "profile:reviewer"}, headers=AUTH)
    assert [row["id"] for row in listing.json()["tasks"]] == [request_id]
    shown = client.get(f"/api/tasks/{request_id}", headers=AUTH).json()
    assert shown["status"] == "queued"
    assert shown["handler"] == "profile:reviewer"
    assert shown["payload"] == "look at it"

    assert client.get("/api/tasks/missing", headers=AUTH).status_code == 404
    assert client.get("/api/tasks/", params={"limit": 0}, headers=AUTH).status_code == 422
    assert client.get("/api/tasks/", params={"status": "NOT A WORD"}, headers=AUTH).status_code == (
        400
    )


def test_a_post_that_cannot_be_served_is_refused_with_400(client):
    unknown = _post(client, handler="profile:nobody", payload="x")
    assert unknown.status_code == 400
    assert "nobody" in unknown.json()["detail"]
    assert _post(client, handler="schedule:absent", payload={}).status_code == 400
    assert _post(client, handler="agent:reviewer", payload="x").status_code == 400
    assert _post(client, handler="profile:reviewer", payload="x", extra=1).status_code == 422
    assert client.get("/api/tasks/", headers=AUTH).json() == {"tasks": []}


def test_cancel_and_retry_through_the_routes(client):
    request_id = _post(client, handler="profile:reviewer", payload="x").json()["id"]
    assert client.post(f"/api/tasks/{request_id}/retry", headers=AUTH).status_code == 400

    cancelled = client.post(f"/api/tasks/{request_id}/cancel", headers=AUTH)
    assert cancelled.status_code == 200
    assert cancelled.json()["outcome"] == "cancelled"
    assert client.post(f"/api/tasks/{request_id}/cancel", headers=AUTH).status_code == 400
    assert client.post("/api/tasks/missing/cancel", headers=AUTH).status_code == 404

    retried = client.post(f"/api/tasks/{request_id}/retry", headers=AUTH)
    assert retried.status_code == 201
    assert retried.json()["retry_of"] == request_id
    shown = client.get(f"/api/tasks/{retried.json()['id']}", headers=AUTH).json()
    assert shown["retry_of"] == request_id
    assert shown["payload"] == "x"


def test_a_leg_host_refuses_task_writes_and_serves_reads(client, monkeypatch):
    monkeypatch.setenv("LIONAGI_STUDIO_LEG_HOST", "1")
    refused = _post(client, handler="profile:reviewer", payload="x")
    assert refused.status_code == 403
    assert client.post("/api/tasks/any/cancel", headers=AUTH).status_code == 403
    assert client.get("/api/tasks/", headers=AUTH).status_code == 200


def _args(*argv: str) -> argparse.Namespace:
    root = argparse.ArgumentParser(prog="li")
    task_cli.add_task_subparser(root.add_subparsers(dest="command"))
    return root.parse_args(["task", *argv])


def test_li_task_post_sends_the_bearer_and_its_directory(
    bridge, client, tmp_path, monkeypatch, capsys
):
    monkeypatch.chdir(tmp_path)
    assert task_cli.run_task(_args("post", "profile:reviewer", "--payload", "review it")) == 0
    request_id = capsys.readouterr().out.split()[1]

    assert bridge[0]["method"] == "POST"
    assert bridge[0]["headers"]["Authorization"] == f"Bearer {TOKEN}"
    shown = client.get(f"/api/tasks/{request_id}", headers=AUTH).json()
    assert shown["payload"] == "review it"

    assert task_cli.run_task(_args("list")) == 0
    assert request_id in capsys.readouterr().out
    assert task_cli.run_task(_args("cancel", request_id)) == 0
    assert capsys.readouterr().out.startswith(f"Cancelled: {request_id}")
    assert task_cli.run_task(_args("retry", request_id)) == 0
    assert f"(retry of {request_id})" in capsys.readouterr().out


def test_li_task_without_the_token_is_refused_and_says_why(bridge, monkeypatch, capsys):
    # The daemon keeps its token; the client sends none.
    monkeypatch.setattr("lionhub.serve.cli.studio_client._bearer_for", lambda url: None)
    assert task_cli.run_task(_args("post", "profile:reviewer", "--payload", "x")) == 1
    assert "HTTP 401" in capsys.readouterr().err
    assert "Authorization" not in bridge[0]["headers"]


def test_a_schedule_payload_must_be_a_json_object_before_it_is_sent(bridge, capsys):
    assert task_cli.run_task(_args("post", "schedule:nightly", "--payload", "{not json")) == 1
    assert "JSON object" in capsys.readouterr().err
    assert bridge == []


def test_the_machine_channel_posts_reads_and_refuses_by_kind(bridge, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    posted = task_cli.machine_result(["post", "profile:reviewer", "--payload", "hi"])
    assert posted["status"] == "queued"
    request_id = posted["id"]

    listing = task_cli.machine_result(["list", "--handler", "profile:reviewer"])
    assert [row["id"] for row in listing["tasks"]] == [request_id]
    assert listing["filters"] == {"status": None, "handler": "profile:reviewer"}
    assert task_cli.machine_result(["show", request_id])["task"]["id"] == request_id

    with pytest.raises(MachineError) as missing:
        task_cli.machine_result(["cancel", "missing"])
    assert missing.value.kind == "not_found"
    with pytest.raises(MachineError) as bad:
        task_cli.machine_result(["post", "profile:nobody", "--payload", "x"])
    assert bad.value.kind == "invalid_input"
    with pytest.raises(MachineError) as unknown:
        task_cli.machine_result(["post", "profile:reviewer", "--bogus"])
    assert unknown.value.kind == "invalid_input"


def test_the_machine_channel_reports_a_daemon_that_does_not_answer(monkeypatch, store):
    def _down(request, timeout=None):
        raise ConnectionRefusedError(61, "Connection refused")

    monkeypatch.setattr(_ssrf, "open_url", _down)
    with pytest.raises(MachineError) as down:
        task_cli.machine_result(["list"])
    assert down.value.kind == "unavailable"
    assert "nothing was read or written" in str(down.value)
