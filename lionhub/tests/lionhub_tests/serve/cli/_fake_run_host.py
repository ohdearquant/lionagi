# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""One fake run host for the ``li remote`` tests, served over HTTP or in place of ``_call``.

``test_remote.py`` serves it on a loopback socket to check what goes over the wire;
``test_remote_record.py`` installs it in place of ``remote._call``. Both route the leg-host
endpoints through the same :meth:`FakeRunHost.answer`, so a change to what a host answers is
made once.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any

import pytest

TOKEN = "example-remote-value"  # noqa: S105 (a test value, never a real credential)
HEAD = "0123456789abcdef0123456789abcdef01234567"
INV = "0123abcd4567"


@dataclass
class FakeRunHost:
    """Answers the leg-host protocol and records what it was sent.

    ``statuses`` maps an invocation to the statuses it reports, read front to back with the last
    one repeating; an invocation it does not name reports ``running``, and one in ``unknown`` is
    not found.
    """

    leg_host: bool = True
    echo_head: bool = True
    named_account: bool = True
    echo_account: bool = True
    cancel_fails: bool = False
    redirect: bool = False
    takes_inputs: bool = True
    max_blob_bytes: int = 1024
    echo_inputs: bool = True
    takes_outputs: bool = True
    echo_outputs: bool = True
    statuses: dict[str, list[str]] = field(default_factory=lambda: {INV: ["completed"]})
    unknown: tuple[str, ...] = ()
    held: set[str] = field(default_factory=set)
    kept: dict[str, bytes] = field(default_factory=dict)
    outputs_record: list[dict] | None = None
    port: int = 0
    # Every request as (method, path); over HTTP, ``seen`` also keeps its Authorization and Host.
    calls: list[tuple[str, str]] = field(default_factory=list)
    seen: list[tuple[str, str, str | None, str | None]] = field(default_factory=list)
    bodies: list[dict] = field(default_factory=list)
    uploads: list[tuple[str, bytes, str | None]] = field(default_factory=list)

    def __post_init__(self) -> None:
        # Reading a status consumes it, so keep a copy: a list the caller shares or
        # parametrizes stays as it was passed.
        self.statuses = {inv: list(queue) for inv, queue in self.statuses.items()}

    def answer(
        self,
        method: str,
        path: str,
        body: dict | None = None,
        *,
        data: bytes = b"",
        content_type: str | None = None,
    ) -> tuple[int, Any] | None:
        """The status and body a run host gives this request, or None for a path it does not serve.

        A body of bytes is a blob; anything else is sent as JSON.
        """
        self.calls.append((method, path))
        if method == "GET":
            return self._get(path)
        if method == "POST":
            return self._post(path, body or {})
        if method == "PUT" and path.startswith("/api/leg-blobs/"):
            digest = path.rsplit("/", 1)[-1]
            self.uploads.append((digest, data, content_type))
            self.held.add(digest)
            return 200, {"sha256": digest, "size": len(data), "stored": True}
        return None

    def _get(self, path: str) -> tuple[int, Any] | None:
        if self.redirect:
            return 302, None
        if path == "/api/launches/capabilities":
            caps = {"leg_host": self.leg_host, "pinned_head": self.leg_host, "max_concurrent": 2}
            if self.named_account:
                caps["named_account"] = self.leg_host
            if self.takes_inputs:
                caps.update(inputs=True, max_inputs=64, max_blob_bytes=self.max_blob_bytes)
            if self.takes_outputs:
                caps.update(outputs=True, max_outputs=64)
            return 200, caps
        if path.startswith("/api/leg-blobs/") and path.endswith("/stat"):
            digest = path.split("/")[3]
            return 200, {"sha256": digest, "present": digest in self.held, "size": None}
        if path.startswith("/api/leg-blobs/") and path.split("/")[3] in self.kept:
            return 200, self.kept[path.split("/")[3]]
        if path.startswith("/api/invocations/"):
            inv = path.rsplit("/", 1)[-1]
            if inv in self.unknown:
                return 404, {"detail": "no such run"}
            queue = self.statuses.get(inv) or ["running"]
            return 200, {"id": inv, "status": queue.pop(0) if len(queue) > 1 else queue[0]}
        if path == f"/api/launches/{INV}/result":
            stored = {"invocation_id": INV, "status": "completed", "result": "LGTM"}
            stored["truncated"] = False
            if self.outputs_record is not None:
                stored["outputs"] = self.outputs_record
            return 200, stored
        return None

    def _post(self, path: str, body: dict) -> tuple[int, Any] | None:
        if path == "/api/launches/":
            self.bodies.append(body)
            reply = {"invocation_id": INV, "action_kind": "agent"}
            if self.echo_head:
                reply["action_head"] = body.get("action_head")
            if self.echo_account and "action_account" in body:
                reply["action_account"] = body["action_account"]
            if self.echo_inputs and "action_inputs" in body:
                reply["action_inputs"] = body["action_inputs"]
            if self.echo_outputs and "action_outputs" in body:
                reply["action_outputs"] = body["action_outputs"]
            return 202, reply
        if path.startswith("/api/invocations/") and path.endswith("/cancel"):
            if self.cancel_fails:
                return 500, {"detail": "cancel failed"}
            return 202, {"invocation_id": path.split("/")[3], "status": "cancelling"}
        return None


def http_handler(host: FakeRunHost) -> type[BaseHTTPRequestHandler]:
    """A request handler that serves *host* and records each request's bearer and Host."""

    class _Handler(BaseHTTPRequestHandler):
        def _serve(self) -> None:
            host.seen.append(
                (
                    self.command,
                    self.path,
                    self.headers.get("Authorization"),
                    self.headers.get("Host"),
                )
            )
            data = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            body = json.loads(data or b"{}") if self.command == "POST" else None
            answered = host.answer(
                self.command,
                self.path,
                body,
                data=data,
                content_type=self.headers.get("Content-Type"),
            )
            status, payload = answered if answered is not None else (404, {"detail": "no"})
            if status == 302:
                self.send_response(302)
                self.send_header("Location", "http://127.0.0.1:9/")
                self.end_headers()
                return
            blob = isinstance(payload, bytes)
            raw = payload if blob else json.dumps(payload).encode()
            self.send_response(status)
            self.send_header(
                "Content-Type", "application/octet-stream" if blob else "application/json"
            )
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        do_GET = do_POST = do_PUT = _serve  # noqa: N815 (stdlib handler API)

        def log_message(self, *args: object) -> None:
            pass

    return _Handler


def install_call(monkeypatch: pytest.MonkeyPatch, **fields: Any) -> FakeRunHost:
    """Answer ``remote._call`` from a new host built from *fields*, and return the host.

    A request the host does not serve fails the test, so an unexpected call is never mistaken
    for a host that refused it.
    """
    from lionhub.serve.cli import remote as remote_cli

    host = FakeRunHost(**fields)

    def _call(
        remote: Any,
        method: str,
        path: str,
        body: dict | None = None,
        *,
        upload: Path | None = None,
        download: tuple[Path, str, int] | None = None,
        timeout: float | None = None,
        connection: Any = None,
    ) -> Any:
        answered = host.answer(
            method,
            path,
            body,
            data=upload.read_bytes() if upload is not None else b"",
            content_type="application/octet-stream" if upload is not None else None,
        )
        if answered is None:
            raise AssertionError(f"unexpected request {method} {path}")
        status, payload = answered
        if status >= 300:
            detail = payload.get("detail") if isinstance(payload, dict) else None
            raise remote_cli.RemoteError(detail or f"status {status}", status=status)
        if download is not None:
            download[0].write_bytes(payload)
            return None
        return payload

    monkeypatch.setattr(remote_cli, "_call", _call)
    return host
