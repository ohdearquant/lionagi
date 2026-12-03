# SPDX-License-Identifier: Apache-2.0
"""``li session``: named interactive provider sessions in a terminal (ADR-0143)."""

from __future__ import annotations

import argparse
import os
import time
from typing import Any

from lionhub.serve.cli.registration import CliDeclaration, auto_register

# The fields a session read returns. Named rather than passed through, so a column added
# for internal use later is not published by accident.
_FIELDS = (
    "name",
    "state",
    "profile",
    "provider",
    "model",
    "effort",
    "account",
    "codex_home",
    "provider_session_id",
    "cwd",
    "terminal",
    "pid",
    "launch",
    "started_at",
    "ended_at",
    "end_reason",
    "exit_code",
    "accounts",
)

_NEEDS_A_TERMINAL = (
    "it runs the provider's interactive program in the caller's terminal for as long as "
    "the session lives, so it is started from a shell"
)


_RUNS_COMMANDS = (
    "each pass runs the read and delivery commands it is given, so it is started from a "
    "shell or a schedule"
)

_NOTE_IS_TEXT = (
    "it prints the note's text as stored and replaces it from a file or stdin, neither of "
    "which has a form in a machine result in this version"
)


def _name_argument(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("name", help="Session name.")


def _list_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--all", action="store_true", help="Include ended sessions, newest first.")
    parser.add_argument("--limit", type=int, default=50, help="At most this many (default 50).")


def add_session_subparser(subparsers: argparse._SubParsersAction) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        "session",
        help="Run Claude Code or Codex interactively in this terminal under a name.",
    )
    commands = parser.add_subparsers(dest="session_command", required=True)

    start = commands.add_parser(
        "start", help="Start a named session in this terminal and run it until it exits."
    )
    _name_argument(start)
    start.add_argument(
        "-a", "--agent", required=True, help="Agent profile whose model and account to run."
    )
    start.add_argument("--account", help="Subscription account (overrides the profile's).")
    start.add_argument("--cwd", help="Directory to run in (default: the current one).")

    resume = commands.add_parser(
        "resume", help="Relaunch an ended session's conversation in this terminal."
    )
    _name_argument(resume)
    resume.add_argument("--account", help="Subscription account (default: the one it last ran on).")

    _name_argument(commands.add_parser("end", help="Stop a live session."))
    _list_arguments(commands.add_parser("list", help="List live sessions."))
    _name_argument(commands.add_parser("show", help="Show one session."))

    watch = commands.add_parser("watch", help="Wake a live session when messages arrive for it.")
    _name_argument(watch)
    watch.add_argument(
        "--source",
        required=True,
        help="Where its messages are: team:TEAM/MEMBER, or command (with --read).",
    )
    watch.add_argument(
        "--read",
        help=(
            "With --source command: a command that prints one JSON message per line "
            '({"id", "at", "from", "subject"}), oldest first; split like a shell line, '
            "run without a shell."
        ),
    )
    watch.add_argument(
        "--deliver",
        help=(
            "The command that hands the wake to the session, on its stdin; split like a shell "
            "line and run without a shell. Placeholders: {session} {tty} {pid} "
            "{provider_session_id}. Without it the wake is printed."
        ),
    )
    watch.add_argument(
        "--template",
        help="The wake text per message from {id} {from} {subject} {at} (default: {id} from {from}).",
    )
    watch.add_argument("--once", action="store_true", help="One pass, then exit (for a schedule).")
    watch.add_argument(
        "--min-interval",
        type=float,
        default=0.0,
        help="Seconds between wakes, kept across --once runs (default 0).",
    )
    watch.add_argument(
        "--poll", type=float, default=5.0, help="Seconds between passes without --once (default 5)."
    )
    watch.add_argument(
        "--timeout",
        type=float,
        default=30.0,
        help="Seconds a read or delivery command may run before its pass fails (default 30).",
    )

    note = commands.add_parser("note", help="Print or replace a session's loop note.")
    _name_argument(note)
    note.add_argument(
        "--set", metavar="FILE", help="Replace the note with FILE's text, or stdin's with -."
    )
    note.add_argument(
        "--expected-version",
        type=int,
        help="With --set: refuse unless the note is at this version (0 when it has none).",
    )
    return parser


def public_session(row: dict[str, Any]) -> dict[str, Any]:
    out = {key: row.get(key) for key in _FIELDS}
    if row.get("recorded") is False:
        # Found dead by a read that could not write: the end is this read's finding.
        out["end_recorded"] = False
    return out


def _terminal() -> str:
    """The controlling terminal's path, or a refusal when there is none."""
    from lionhub.agent.interactive_sessions import InteractiveSessionError

    if not (os.isatty(0) and os.isatty(1)):
        raise InteractiveSessionError(
            "invalid_input", f"an interactive session needs a terminal: {_NEEDS_A_TERMINAL}."
        )
    return os.ttyname(0)


def _when(value: Any) -> str:
    if value is None:
        return "-"
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(value)))


def _print_row(row: dict[str, Any]) -> None:
    model = f"{row.get('provider')}/{row.get('model') or '-'}"
    print(
        f"{row['name']:<24} {row['state']:<8} {model:<32} {row.get('account') or '-':<12} "
        f"pid {row.get('pid') or '-':<8} {row.get('terminal') or '-'}"
    )


def _print_detail(row: dict[str, Any]) -> None:
    for key in _FIELDS:
        value = row.get(key)
        if key in ("started_at", "ended_at"):
            value = _when(value)
        elif key == "accounts":
            value = (
                ", ".join(
                    f"{move.get('from') or '-'} -> {move.get('to') or '-'} at {_when(move.get('at'))}"
                    for move in value or []
                )
                or "-"
            )
        print(f"{key + ':':<21} {'-' if value is None else value}")


def _print_pass(name: str, key: str, result: dict[str, Any]) -> None:
    from lionhub.orchestration.console import log_error

    from .session_watch import clean_field

    what = result["result"]
    if what == "failed":
        log_error(f"{name} <- {key}: failed: {result['error']}")
        return
    if what == "delivered":
        ids = ", ".join(clean_field(message_id) for message_id in result["delivered"])
        repeat = " (repeat)" if result["repeat"] else ""
        print(f"{name} <- {key}: delivered {len(result['delivered'])} ({ids}){repeat}")
        return
    print(f"{name} <- {key}: {what.replace('_', ' ')}")


async def _watch(args: argparse.Namespace) -> int:
    from lionagi.ln.concurrency import sleep
    from lionhub.agent.interactive_sessions import InteractiveSessionError

    from . import session_watch as watch

    for flag, value, floor in (
        ("--min-interval", args.min_interval, 0.0),
        ("--timeout", args.timeout, 0.1),
        ("--poll", args.poll, 1.0),
    ):
        if not value >= floor:
            raise InteractiveSessionError("invalid_input", f"{flag} must be at least {floor:g}")
    source = watch.parse_source(args.source, args.read)
    deliver = watch.split_command(args.deliver, "--deliver") if args.deliver is not None else None
    options = {
        "deliver": deliver,
        "template": watch.validate_template(args.template or watch.DEFAULT_TEMPLATE),
        "min_interval": args.min_interval,
        "timeout": args.timeout,
    }
    if args.once:
        result = await watch.watch_pass(args.name, source, **options)
        _print_pass(args.name, source.key, result)
        return 1 if result["result"] == "failed" else 0
    try:
        while True:
            result = await watch.watch_pass(args.name, source, hold=True, **options)
            _print_pass(args.name, source.key, result)
            await sleep(args.poll)
    finally:
        # Best effort: a watcher that dies without this holds nothing once its process is gone.
        await watch.release_watch(args.name, source)


async def _note(args: argparse.Namespace) -> int:
    import sys
    from pathlib import Path

    from lionhub.agent.interactive_sessions import InteractiveSessionError
    from lionhub.state.db import StateDB

    from . import session_watch as watch

    if args.set is None:
        if args.expected_version is not None:
            raise InteractiveSessionError("invalid_input", "--expected-version goes with --set")
        async with StateDB() as db:
            note = await watch.read_note(db, args.name)
        text = note["text"]
        sys.stdout.write(text if text.endswith("\n") or not text else text + "\n")
        return 0
    try:
        text = sys.stdin.read() if args.set == "-" else Path(args.set).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise InteractiveSessionError("invalid_input", f"--set {args.set}: {exc}") from None
    async with StateDB() as db:
        written = await watch.write_note(
            db, args.name, text, expected_version=args.expected_version
        )
    print(f"Note of {args.name} is at version {written['version']}.")
    return 0


async def _human(args: argparse.Namespace) -> int:
    from lionhub.agent import interactive_sessions as sessions
    from lionhub.state.db import StateDB

    command = args.session_command
    if command == "watch":
        return await _watch(args)
    if command == "note":
        return await _note(args)
    if command == "start":
        return await sessions.start_session(
            args.name,
            profile=args.agent,
            terminal=_terminal(),
            cwd=args.cwd,
            account=args.account,
        )
    if command == "resume":
        return await sessions.resume_session(args.name, terminal=_terminal(), account=args.account)
    if command == "end":
        result = await sessions.end_session(args.name)
        row = result["session"]
        if result["outcome"] == "still_running":
            print(f"Session {row['name']} is still running (pid {row.get('pid')}).")
            return 1
        if result["outcome"] == "closed_unchecked":
            print(
                f"Session {row['name']} closed. Its process (pid {row.get('pid')}) could not "
                "be checked, so nothing was signalled; stop it yourself if it still runs."
            )
            return 0
        if result["ended"]:
            print(f"Session {row['name']} ended.")
        else:
            print(f"Session {row['name']} had already ended ({result['outcome']}).")
        return 0
    async with StateDB() as db:
        if command == "list":
            rows = await sessions.list_sessions(db, include_ended=args.all, limit=args.limit)
            if not rows:
                print("No sessions." if args.all else "No live sessions.")
            for row in rows:
                _print_row(row)
            return 0
        _print_detail(await sessions.get_session(db, args.name))
        return 0


@auto_register(
    area="session",
    cli=CliDeclaration(seed="session", parser_factory=add_session_subparser),
)
def run_session(args: argparse.Namespace) -> int:
    from lionagi.ln.concurrency import run_async
    from lionhub.agent.interactive_sessions import InteractiveSessionError
    from lionhub.orchestration.console import log_error

    try:
        return run_async(_human(args))
    except InteractiveSessionError as exc:
        log_error(str(exc))
        return 1


# ── the machine channel: list, show and end; start and resume need a terminal ───────────────


def _refusal(exc: Exception) -> Exception:
    from .machine import MachineError

    return MachineError(getattr(exc, "kind", "internal"), str(exc))


async def _machine_list_data(include_ended: bool, limit: int) -> dict[str, Any]:
    from lionhub.agent.interactive_sessions import list_sessions

    from .machine import available, readonly_state_db

    async with readonly_state_db() as (db, why):
        if db is None:
            return {"sessions": why}
        rows = await list_sessions(db, include_ended=include_ended, limit=limit, persist=False)
    return {"sessions": available([public_session(row) for row in rows])}


async def _machine_show_data(name: str) -> dict[str, Any]:
    from lionhub.agent.interactive_sessions import get_session, validate_session_name

    from .machine import readonly_state_db, store_unreachable

    validate_session_name(name)
    async with readonly_state_db() as (db, why):
        if db is None:
            raise store_unreachable(why, f"session {name!r}")
        return public_session(await get_session(db, name, persist=False))


async def _machine_end_data(name: str) -> dict[str, Any]:
    from lionhub.agent.interactive_sessions import end_session, validate_session_name
    from lionhub.state.db import StateDB, state_db_known_absent
    from lionhub.state.engine import mask_db_url

    from .machine import MachineError

    validate_session_name(name)
    if state_db_known_absent():
        raise MachineError(
            "not_found",
            f"{mask_db_url(StateDB().url)} does not exist; there are no sessions to end",
        )
    result = await end_session(name)
    return {
        "session": public_session(result["session"]),
        "ended": result["ended"],
        "outcome": result["outcome"],
    }


def _machine_list(argv: list[str]) -> dict[str, Any]:
    from lionagi.ln.concurrency import run_async

    from .machine import MachineError, machine_parser, parse_machine_argv

    parser = machine_parser("li session list")
    _list_arguments(parser)
    args = parse_machine_argv(parser, argv)
    if args.limit < 1:
        raise MachineError("invalid_input", "--limit must be at least 1")
    return run_async(_machine_list_data(args.all, args.limit))


def _machine_named(argv: list[str], prog: str, reader: Any) -> dict[str, Any]:
    from lionagi.ln.concurrency import run_async
    from lionhub.agent.interactive_sessions import InteractiveSessionError

    from .machine import machine_parser, parse_machine_argv

    parser = machine_parser(prog)
    _name_argument(parser)
    args = parse_machine_argv(parser, argv)
    try:
        return run_async(reader(args.name))
    except InteractiveSessionError as exc:
        raise _refusal(exc) from None


def machine_result(argv: list[str]) -> dict[str, Any]:
    from .machine import machine_subcommand

    return machine_subcommand(
        "session",
        argv,
        {
            "list": _machine_list,
            "show": lambda rest: _machine_named(rest, "li session show", _machine_show_data),
            "end": lambda rest: _machine_named(rest, "li session end", _machine_end_data),
        },
        without_seam={
            "start": _NEEDS_A_TERMINAL,
            "resume": _NEEDS_A_TERMINAL,
            "watch": _RUNS_COMMANDS,
            "note": _NOTE_IS_TEXT,
        },
    )
