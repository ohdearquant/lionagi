# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Regression test: `li schedule` CLI requests must hit routes Studio serves.

Guards against client/server path-prefix drift. Schedule routes are
registered via @studio_route("/schedules/...") in the daemon's own route inventory, and every
registered route is mounted at f"/api{route.path}" (see lionhub/src/lionhub/serve/daemon/app.py),
so the served prefix is /api/schedules. The CLI's _api() helper previously built URLs as
f"{_base_url()}/schedules{path}" (missing the /api prefix), so every
`li schedule` subcommand 404'd against a running `li studio` daemon.

This exercises the real argparse + dispatch + _api() URL construction for
every CLI subcommand, stubbing only the request boundary
(lionagi.ln._ssrf.open_url), then checks the resulting (method, path) against
the daemon application's actual route table — so a future prefix or path
change on either side fails this test instead of silently 404ing at runtime.
"""

from __future__ import annotations

import argparse
from urllib.parse import urlsplit

import pytest

fastapi = pytest.importorskip("fastapi", reason="studio extra not installed")

# Build the daemon application at module level — before any fixture elsewhere in the
# test session might clear the route registry — mirroring the safe-import pattern in
# apps/studio/backend/tests/lionagi_studio_tests/server/test_route_registry.py.
from starlette.routing import Match  # noqa: E402

from lionhub.serve.daemon.app import create_daemon_app  # noqa: E402

_live_app = create_daemon_app()


def _is_served(method: str, path: str) -> bool:
    """True if some route on the live app fully matches (method, path)."""
    scope = {"type": "http", "method": method, "path": path, "root_path": ""}
    for route in _live_app.routes:
        match, _ = route.matches(scope)
        if match == Match.FULL:
            return True
    return False


class _FakeResponse:
    """Stand-in for the `with open_url(...) as resp:` context."""

    def __init__(self, body: bytes) -> None:
        self._body = body

    def __enter__(self) -> _FakeResponse:
        return self

    def __exit__(self, *exc: object) -> bool:
        return False

    def read(self) -> bytes:
        return self._body


def _run_and_capture(monkeypatch, args: argparse.Namespace) -> tuple[str, str, str | None]:
    """Run a real `li schedule` dispatch, capturing the request the
    CLI's _api() helper would have sent — without any real network I/O."""
    from lionhub.serve.cli.schedule import run_schedule

    captured: dict[str, str | None] = {}

    def _fake_urlopen(req, timeout=10):  # noqa: ARG001
        captured["method"] = req.get_method()
        captured["path"] = urlsplit(req.full_url).path
        captured["content_type"] = req.get_header("Content-type")
        if args.schedule_action == "list":
            return _FakeResponse(
                b'{"schedules":[],"limit":100,"offset":0,"total":0,"truncated":false}'
            )
        return _FakeResponse(b"{}")

    monkeypatch.setattr("lionagi.ln._ssrf.open_url", _fake_urlopen)
    result = run_schedule(args)
    assert result == 0, f"dispatch failed unexpectedly: action={args.schedule_action}"
    method = captured["method"]
    path = captured["path"]
    assert method is not None
    assert path is not None
    return method, path, captured["content_type"]


def _parse(argv: list[str]) -> argparse.Namespace:
    from lionhub.orchestration.schedule.parsing import add_schedule_subparser

    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command")
    add_schedule_subparser(sub)
    return parser.parse_args(argv)


@pytest.mark.parametrize(
    "argv",
    [
        ["schedule", "list"],
        ["schedule", "get", "sched-abc"],
        ["schedule", "create", "my-sched", "--cron", "0 * * * *", "--prompt", "ping"],
        ["schedule", "enable", "sched-abc"],
        ["schedule", "disable", "sched-abc", "--reason", "planned maintenance"],
        ["schedule", "trigger", "sched-abc"],
        ["schedule", "delete", "sched-abc"],
        ["schedule", "runs", "sched-abc"],
    ],
    ids=["list", "get", "create", "enable", "disable", "trigger", "delete", "runs"],
)
def test_schedule_cli_paths_are_served(monkeypatch, argv):
    """Every `li schedule` subcommand's request must resolve against a real
    Studio route (method + path), not just look plausible."""
    args = _parse(argv)
    method, path, content_type = _run_and_capture(monkeypatch, args)
    assert _is_served(method, path), (
        f"li schedule {argv[1]} builds {method} {path}, which is not served "
        f"by the live Studio app — client/server route drift"
    )
    if method not in {"GET", "HEAD", "OPTIONS"}:
        assert content_type == "application/json", (
            f"li schedule {argv[1]} sends unsafe {method} without declaring application/json"
        )
