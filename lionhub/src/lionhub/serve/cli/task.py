# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""`li task`: post, list, show, cancel and retry task requests (ADR-0071 Amendment 1).

Every subcommand is one call to the Studio daemon's ``/api/tasks`` routes, so a request posted
here and one posted through the ``task.*`` MCP verbs are written by the same function in the
daemon. ``post`` sends the directory it runs in as the request's ``submit_cwd``.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from typing import Any
from urllib.parse import quote, urlencode

from lionhub.serve.cli.registration import CliDeclaration, auto_register

__all__ = ("add_task_subparser", "machine_result", "run_task")

_API_TIMEOUT_SECONDS = 15.0

# The subcommands that have the daemon queue a run. The daemon runs outside the asking
# process's tree, so the refusal for a caller inside an agent happens here.
_STARTS_RUNS = frozenset({"post", "retry"})

_SUBCOMMANDS = ("post", "list", "show", "cancel", "retry")


class _ApiError(Exception):
    """A call to ``/api/tasks`` that did not answer with a result.

    ``status`` is the HTTP status, or ``None`` when the daemon did not answer at all.
    """

    def __init__(self, status: int | None, message: str, detail: Any = None) -> None:
        super().__init__(message)
        self.status = status
        self.detail = detail


def _refusal_text(raw: str) -> tuple[str, Any]:
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return raw, None
    detail = parsed.get("detail") if isinstance(parsed, dict) else parsed
    if isinstance(detail, str):
        return detail, None
    if isinstance(detail, dict) and isinstance(detail.get("reason_summary"), str):
        return detail["reason_summary"], detail
    return raw, detail


def _call(
    path: str,
    *,
    method: str = "GET",
    body: dict[str, Any] | None = None,
    query: dict[str, Any] | None = None,
) -> Any:
    import urllib.error

    from lionagi.ln._ssrf import open_url
    from lionhub.orchestration.schedule.parsing import (
        _base_url,
        _is_schedule_request_timeout,
        _schedule_request_timeout_message,
    )
    from lionhub.serve.cli.studio_client import studio_request, with_unauthorized_hint

    url = f"{_base_url()}/api/tasks{path}"
    params = {key: value for key, value in (query or {}).items() if value is not None}
    if params:
        url = f"{url}?{urlencode(params)}"
    request = studio_request(url, method=method, body=body)
    started_at = time.monotonic()
    try:
        with open_url(request, timeout=_API_TIMEOUT_SECONDS) as response:
            raw = response.read()
    except urllib.error.HTTPError as exc:
        text, detail = _refusal_text(exc.read().decode(errors="replace")[:2000])
        message = with_unauthorized_hint(exc.code, f"Studio refused with HTTP {exc.code}: {text}")
        raise _ApiError(exc.code, message, detail) from exc
    except OSError as exc:
        if _is_schedule_request_timeout(exc):
            elapsed = max(0.0, time.monotonic() - started_at)
            message = _schedule_request_timeout_message(
                method=method, url=url, elapsed_seconds=elapsed, limit_seconds=_API_TIMEOUT_SECONDS
            )
            raise _ApiError(None, message, {"completion": "unknown"}) from exc
        raise _ApiError(
            None,
            f"could not reach Studio at {_base_url()}: {exc}. Task requests are served by "
            "`li studio`; nothing was read or written.",
        ) from exc
    if not raw:
        return None
    return json.loads(raw)


def _quote(value: str) -> str:
    return quote(str(value), safe="")


# ── arguments, declared once for the terminal and the machine channel ─────────


def _declare(name: str, parser: argparse.ArgumentParser) -> None:
    if name == "post":
        parser.add_argument(
            "handler",
            help=(
                "What serves the request: profile:<name> runs that agent profile on the payload "
                "as its prompt; schedule:<name> runs that schedule's action with the payload's "
                "keys filling its {{key}} templates."
            ),
        )
        payload = parser.add_mutually_exclusive_group()
        payload.add_argument(
            "--payload",
            default=None,
            help=(
                "For a profile handler, the prompt text. For a schedule handler, a JSON object "
                "with string keys."
            ),
        )
        payload.add_argument(
            "--payload-file",
            default=None,
            help="Read --payload from this file instead; '-' reads standard input.",
        )
        parser.add_argument(
            "--capability",
            dest="capabilities",
            action="append",
            default=None,
            help="A capability the serving worker must hold. Repeat for several.",
        )
        parser.add_argument(
            "--target",
            default="host",
            help="Where the run executes (default host).",
        )
        parser.add_argument(
            "--notify-seat",
            default=None,
            help="The actor whose inbox receives the outcome when the request ends.",
        )
        parser.add_argument(
            "--notify-sender",
            default=None,
            help="The actor the outcome notice is sent as; checked against this directory.",
        )
        parser.add_argument(
            "--notify-command",
            default=None,
            help=(
                "A JSON argv list run once when the request ends. Its argv placeholders are "
                "{run_id} {status} {target} {sender} {reason_code}; the request id is in the "
                "JSON on its standard input."
            ),
        )
    elif name == "list":
        parser.add_argument("--status", default=None, help="Only requests in this status.")
        parser.add_argument(
            "--handler", default=None, help="Only requests with this handler, as profile:<name>."
        )
        parser.add_argument(
            "--limit", type=int, default=50, help="How many requests, newest first (default 50)."
        )
    else:
        parser.add_argument(
            "id", help="The request id, as `li task post` or `li task list` gives it."
        )


_HELP = {
    "post": "Post a task request; prints its id.",
    "list": "List task requests, newest first.",
    "show": "Show one task request with its runs and its notice.",
    "cancel": "Cancel a queued or running task request.",
    "retry": "Post an ended task request again; prints the new id.",
}


def add_task_subparser(subparsers: argparse._SubParsersAction) -> argparse.ArgumentParser:
    task = subparsers.add_parser(
        "task",
        help="Post task requests to the Studio daemon and follow them.",
        description=(
            "A task request is a queued run that a named handler serves: an agent profile or "
            "a schedule's action. The request survives a daemon restart, records the runs "
            "that served it, and notifies its poster when it ends."
        ),
    )
    sub = task.add_subparsers(dest="task_action")
    for name in _SUBCOMMANDS:
        _declare(name, sub.add_parser(name, help=_HELP[name]))
    return task


def _read_payload(handler: str, text: str | None, path: str | None) -> Any:
    """The payload to send: the text as given for a profile, decoded JSON for a schedule."""
    if path is not None:
        if path == "-":
            text = sys.stdin.read()
        else:
            with open(path, encoding="utf-8") as handle:
                text = handle.read()
    if text is None or not handler.startswith("schedule:"):
        return text
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"a schedule handler's payload must be a JSON object: {exc}") from exc


def _post_body(args: argparse.Namespace) -> dict[str, Any]:
    return {
        "handler": args.handler,
        "payload": _read_payload(args.handler, args.payload, args.payload_file),
        "required_capabilities": list(args.capabilities or []),
        "execution_target": args.target,
        "notify_seat": args.notify_seat,
        "notify_sender": args.notify_sender,
        "notify_command": args.notify_command,
        "submit_cwd": os.getcwd(),
    }


def _request(action: str, args: argparse.Namespace) -> Any:
    if action == "post":
        return _call("/", method="POST", body=_post_body(args))
    if action == "list":
        return _call(
            "/", query={"status": args.status, "handler": args.handler, "limit": args.limit}
        )
    if action == "show":
        return _call(f"/{_quote(args.id)}")
    return _call(f"/{_quote(args.id)}/{action}", method="POST")


# ── the terminal ──────────────────────────────────────────────────────────────


def _fmt_time(ts: Any) -> str:
    if not isinstance(ts, (int, float)):
        return "-"
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))


def _print(action: str, args: argparse.Namespace, result: Any) -> None:
    if action in ("post", "retry"):
        line = f"Posted: {result['id']}"
        if result.get("retry_of"):
            line += f"  (retry of {result['retry_of']})"
        print(line)
    elif action == "list":
        tasks = result.get("tasks", [])
        if not tasks:
            print("(no task requests)")
            return
        print(f"{'ID':<34}{'STATUS':<11}{'RUNS':>5}  {'QUEUED':<20}HANDLER")
        for row in tasks:
            print(
                f"{row['id']:<34}{row['status']:<11}{row.get('run_count', 0):>5}  "
                f"{_fmt_time(row.get('queued_at')):<20}{row.get('handler') or '-'}"
            )
    elif action == "show":
        print(json.dumps(result, indent=2))
    else:
        if result.get("outcome") == "cancel_requested":
            print(f"Cancel requested: {args.id}  ({result.get('detail') or 'the run is ending'})")
        else:
            print(f"Cancelled: {args.id}")


@auto_register(area="task", cli=CliDeclaration(seed="task", parser_factory=add_task_subparser))
def run_task(args: argparse.Namespace) -> int:
    action = getattr(args, "task_action", None)
    if action not in _SUBCOMMANDS:
        print(f"Usage: li task <subcommand>  ({'|'.join(_SUBCOMMANDS)})", file=sys.stderr)
        return 1
    if action in _STARTS_RUNS:
        from lionhub.orchestration.console import _refused_inside_an_agent

        if _refused_inside_an_agent():
            return 1
    try:
        result = _request(action, args)
    except (_ApiError, ValueError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    _print(action, args, result or {})
    return 0


# ── the machine channel ───────────────────────────────────────────────────────


def _machine_error(exc: _ApiError):
    from .machine import MachineError

    if exc.status is None:
        return MachineError("unavailable", str(exc), exc.detail)
    if exc.status == 404:
        kind = "not_found"
    elif exc.status in (409, 429):
        # 429 is the waiter cap: well-formed and refused for the queue's state, which a
        # later post can find changed.
        kind = "conflict"
    elif exc.status < 500:
        kind = "invalid_input"
    else:
        kind = "internal"
    detail = exc.detail if isinstance(exc.detail, dict) else None
    return MachineError(kind, str(exc), {"http_status": exc.status, **(detail or {})})


def _machine(action: str, argv: list[str]) -> dict[str, Any]:
    from .machine import MachineError, machine_parser, parse_machine_argv

    parser = machine_parser(f"li task {action}")
    _declare(action, parser)
    args = parse_machine_argv(parser, argv)
    if action in _STARTS_RUNS:
        from .machine_schedule import _refuse_inside_an_agent

        _refuse_inside_an_agent()
    if action == "list" and args.limit < 1:
        raise MachineError("invalid_input", "--limit must be at least 1")
    try:
        result = _request(action, args)
    except _ApiError as exc:
        raise _machine_error(exc) from exc
    except (ValueError, OSError) as exc:
        raise MachineError("invalid_input", str(exc)) from exc
    if not isinstance(result, dict):
        raise MachineError("internal", f"Studio answered `li task {action}` without a result")
    if action == "list":
        return {
            "filters": {"status": args.status, "handler": args.handler},
            "limit": args.limit,
            "tasks": result.get("tasks", []),
        }
    if action == "show":
        return {"task": result}
    return result


def machine_result(argv: list[str]) -> dict[str, Any]:
    """`li task <sub> --machine`."""
    from .machine import machine_subcommand

    return machine_subcommand(
        "task",
        argv,
        {name: (lambda rest, name=name: _machine(name, rest)) for name in _SUBCOMMANDS},
        without_seam={},
    )
