# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""The fake run host the `li remote` tests share, and the home a remote run is kept in.

`LegHost` answers the leg-host protocol and records every request it is sent. The
`served_leg_host` fixture puts it behind a real HTTP server on loopback, for the tests of
what goes over the wire; `connect` puts it behind `http.client.HTTPConnection` in this
process, so the real request code runs and no socket is opened. The `remote_home` fixture
keeps the remotes file, the run directories and the state database under the test's own
temporary directory. Both fixtures live in this directory's conftest.py.
"""

from __future__ import annotations

import io
import json
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from types import SimpleNamespace
from typing import Any, NamedTuple

import pytest

TOKEN = "example-remote-value"  # noqa: S105 (a test value, never a real credential)
TOKEN_ENV = "LIONAGI_REMOTE_LEGBOX_TOKEN"
HEAD = "0123456789abcdef0123456789abcdef01234567"
INV = "0123abcd4567"


@dataclass
class RemoteHome:
    """A test's own home for remote runs. ``root`` holds ``home/``, ``runs/`` and ``state.db``."""

    root: Path

    @property
    def home(self) -> Path:
        return self.root / "home"

    def write_remotes(self, entries: dict[str, Any]) -> None:
        """Replace ``~/.lionagi/remotes.yaml`` with *entries*."""
        (self.home / ".lionagi" / "remotes.yaml").write_text(json.dumps(entries))


def isolate_remote_home(root: Path, monkeypatch: pytest.MonkeyPatch) -> RemoteHome:
    """Point every place a remote run is read from or recorded in under *root*.

    Two remotes, ``legbox`` and ``otherbox``, are configured at an address nothing answers;
    both read their token from ``LIONAGI_REMOTE_LEGBOX_TOKEN``, set to a test value.
    """
    remote_home = RemoteHome(root)
    (remote_home.home / ".lionagi").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(remote_home.home))
    monkeypatch.setenv("LIONAGI_HOME", str(remote_home.home / ".lionagi"))
    monkeypatch.delenv("LIONAGI_STUDIO_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("LIONAGI_RUN_ID", raising=False)
    monkeypatch.setenv(TOKEN_ENV, TOKEN)
    # A remote run is recorded on this machine: a run directory and an invocations row.
    monkeypatch.setattr("lionhub.orchestration.runs.RUNS_ROOT", root / "runs")
    monkeypatch.setattr("lionhub.state.db.DEFAULT_DB_PATH", root / "state.db")
    monkeypatch.setattr("lionhub.state.db.settings", SimpleNamespace(LIONAGI_STATE_DB_URL=None))
    remote_home.write_remotes(
        {
            name: {"url": "http://127.0.0.1:1", "token_env": TOKEN_ENV}
            for name in ("legbox", "otherbox")
        }
    )
    return remote_home


class Request(NamedTuple):
    """One request the host was sent, with the bearer and the Host it carried."""

    method: str
    path: str
    auth: str | None
    host: str | None


@dataclass
class LegHost:
    """A run host's answers to the leg-host protocol, set per test, and the requests it got.

    ``statuses`` maps a run to the statuses its record reports, read front to back with the
    last one repeating. A run not listed reports ``running``; a run in ``unknown`` answers 404.
    The ``takes_*`` and ``named_account`` flags are what the capabilities offer; the
    ``echo_*`` flags say whether a launch's answer confirms each field it was sent.
    """

    statuses: dict[str, list[str]] = field(default_factory=lambda: {INV: ["running", "completed"]})
    unknown: tuple[str, ...] = ()
    leg_host: bool = True
    named_account: bool = True
    takes_inputs: bool = True
    takes_outputs: bool = True
    echo_head: bool = True
    echo_account: bool = True
    echo_inputs: bool = True
    echo_outputs: bool = True
    cancel_fails: bool = False
    redirect: bool = False
    held: set[str] = field(default_factory=set)
    kept: dict[str, bytes] = field(default_factory=dict)
    outputs_record: list[dict[str, Any]] | None = None
    port: int | None = None
    seen: list[Request] = field(default_factory=list)
    bodies: list[dict[str, Any]] = field(default_factory=list)
    uploads: list[tuple[str, bytes, str | None]] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.statuses = {inv: list(values) for inv, values in self.statuses.items()}

    def sent(self) -> list[tuple[str, str]]:
        """The method and path of each request, in the order they arrived."""
        return [(request.method, request.path) for request in self.seen]

    def handle(self, method: str, path: str, headers: Any, body: bytes) -> tuple[int, Any]:
        """Record the request, then answer it."""
        self.seen.append(Request(method, path, headers.get("Authorization"), headers.get("Host")))
        return self.answer(method, path, headers, body)

    def answer(self, method: str, path: str, headers: Any, body: bytes) -> tuple[int, Any]:
        """The status and body the host answers with: bytes are sent as they are, else JSON."""
        if method == "GET":
            return self._get(path)
        if method == "PUT":
            digest = path.rsplit("/", 1)[-1]
            self.uploads.append((digest, body, headers.get("Content-Type")))
            self.held.add(digest)
            return 200, {"sha256": digest, "size": len(body), "stored": True}
        if path == "/api/launches/":
            sent = json.loads(body or b"{}")
            self.bodies.append(sent)
            reply = {"invocation_id": INV, "action_kind": "agent"}
            if self.echo_head:
                reply["action_head"] = sent.get("action_head")
            for name, echo in (
                ("action_account", self.echo_account),
                ("action_inputs", self.echo_inputs),
                ("action_outputs", self.echo_outputs),
            ):
                if echo and name in sent:
                    reply[name] = sent[name]
            return 202, reply
        if self.cancel_fails:
            return 500, {"detail": "cancel failed"}
        return 202, {"invocation_id": INV, "status": "cancelling"}

    def _get(self, path: str) -> tuple[int, Any]:
        if self.redirect:
            return 302, None
        if path == "/api/launches/capabilities":
            caps: dict[str, Any] = {
                "leg_host": self.leg_host,
                "pinned_head": self.leg_host,
                "max_concurrent": 2,
            }
            if self.named_account:
                caps["named_account"] = self.leg_host
            if self.takes_inputs:
                caps.update(inputs=True, max_inputs=64, max_blob_bytes=1024)
            if self.takes_outputs:
                caps.update(outputs=True, max_outputs=64)
            return 200, caps
        if path.startswith("/api/leg-blobs/"):
            digest = path.split("/")[3]
            if path.endswith("/stat"):
                return 200, {"sha256": digest, "present": digest in self.held, "size": None}
            if digest in self.kept:
                return 200, self.kept[digest]
        if path.startswith("/api/invocations/"):
            inv = path.rsplit("/", 1)[-1]
            if inv in self.unknown:
                return 404, {"detail": "no such run"}
            queue = self.statuses.get(inv) or ["running"]
            return 200, {"id": inv, "status": queue.pop(0) if len(queue) > 1 else queue[0]}
        if path == f"/api/launches/{INV}/result":
            stored: dict[str, Any] = {
                "invocation_id": INV,
                "status": "completed",
                "result": "LGTM",
                "truncated": False,
            }
            if self.outputs_record is not None:
                stored["outputs"] = self.outputs_record
            return 200, stored
        return 404, {"detail": "no"}


def _encoded(payload: Any) -> tuple[bytes, str]:
    if isinstance(payload, bytes):
        return payload, "application/octet-stream"
    return (b"" if payload is None else json.dumps(payload).encode()), "application/json"


def handler_for(host: LegHost) -> type[BaseHTTPRequestHandler]:
    """A request handler that answers from *host*, for a real HTTP server."""

    class _Handler(BaseHTTPRequestHandler):
        def _serve(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            status, payload = host.handle(
                self.command, self.path, self.headers, self.rfile.read(length)
            )
            raw, content_type = _encoded(payload)
            self.send_response(status)
            if 300 <= status < 400:
                self.send_header("Location", "http://127.0.0.1:9/")
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        do_GET = do_POST = do_PUT = _serve  # noqa: N815 (stdlib handler API)

        def log_message(self, *args: object) -> None:
            pass

    return _Handler


class _Response(io.BytesIO):
    def __init__(self, status: int, raw: bytes) -> None:
        super().__init__(raw)
        self.status = status


def connect(host: LegHost, monkeypatch: pytest.MonkeyPatch) -> LegHost:
    """Answer every connection `li remote` opens from *host*, in this process.

    The connection reports a loopback peer, so the request code's peer and Host checks run
    as they do against a real host on this machine.
    """

    class _Connection:
        def __init__(self, address: str, port: int, timeout: float | None = None) -> None:
            self.sock = SimpleNamespace(getpeername=lambda: ("127.0.0.1", port))
            self._answer: tuple[int, Any] = (500, None)

        def connect(self) -> None:
            pass

        def request(self, method: str, path: str, body: Any = None, headers: Any = None) -> None:
            raw = body.read() if hasattr(body, "read") else (body or b"")
            self._answer = host.handle(method, path, headers or {}, raw)

        def getresponse(self) -> _Response:
            status, payload = self._answer
            return _Response(status, _encoded(payload)[0])

        def close(self) -> None:
            pass

    # Imported here, so that loading this directory's conftest imports no `li remote` code.
    from lionhub.serve.cli import remote as remote_cli

    monkeypatch.setattr(remote_cli.http.client, "HTTPConnection", _Connection)
    return host
