# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""``li hooks run``: answer a Claude Code or Codex hook event from lionagi's hook registry.

A harness session names ``li hooks run <event> --harness claude|codex`` as its hook command for an
event (ADR-0048 Amendment 3). The dispatcher reads the harness's envelope on stdin, runs the
``hooks_external`` entries registered for that event one at a time, and writes one answer for all
of them. The commands the entries name stay wherever their owner keeps them.

The exit contract is what a harness relies on. On ``PreToolUse`` the dispatcher exits 0 or 2 and
nothing else: its own failure is answered there as a deny. On every other event its own failure
exits 1, never 2.

Nothing from an envelope is written anywhere except the SHA-256 of its session id, which names the
session's window record under ``hook_sessions/`` in the lionagi home.

Every entry runs with ``LIONAGI_HOOKS_DISPATCHING`` set to the SHA-256 of the dispatched session id.
A dispatch whose envelope's session id hashes to that mark is the dispatcher inside its own dispatch
and answers nothing, so a registry that names the dispatcher among its own entries ends at the first
level; a session started from an entry dispatches its own events normally.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import errno
import hashlib
import json
import math
import os
import re
import shlex
import shutil
import stat
import sys
import tempfile
import time
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO, NoReturn, TextIO

try:
    import fcntl as _fcntl
except ImportError:  # pragma: no cover - Windows
    _fcntl = None  # type: ignore[assignment]

__all__ = (
    "DEFAULT_DEADLINE_SECONDS",
    "FAIL_OPEN_ENV",
    "HARNESSES",
    "NESTED_ENV",
    "DispatchResult",
    "add_run_arguments",
    "dispatch",
    "is_dispatcher_command",
    "project_settings_record",
    "run_hooks_dispatch",
    "settings_fault",
)

# The whole dispatch's bound when the command line names none. A harness's own timeout for a
# hook command is 60 seconds by default, and the dispatch has to answer before it.
DEFAULT_DEADLINE_SECONDS = 50.0

# Set to "1", a PreToolUse dispatch that fails on its own answers no decision instead of a deny,
# never an allow, so the harness's own permission flow decides the call. It admits no untrusted
# entry and changes nothing else.
FAIL_OPEN_ENV = "LIONAGI_HOOKS_DISPATCH_FAIL_OPEN"

HARNESSES = ("claude", "codex")

# Set in every entry's environment to the SHA-256 of the dispatched session id. A dispatch whose
# envelope's session id hashes to it answers nothing, so a registry that names the dispatcher among
# its own entries cannot start one dispatch after another for the same session. An envelope with
# no session id sets it to _NO_SESSION_MARK instead, and a dispatch started under that mark whose
# own envelope has no session id either is the dispatcher's own failure: it cannot tell itself
# from the dispatch that started it, so it runs no entry and says so.
NESTED_ENV = "LIONAGI_HOOKS_DISPATCHING"
_NO_SESSION_MARK = "no-session"

_PREFIX = "lionagi hooks"
_NESTED_LINE = (
    f"{_PREFIX}: started from a hook entry of this session's own dispatch ({NESTED_ENV}), so it "
    "answers nothing\n"
)
_CONTEXT_CAP_BYTES = 256 * 1024
_SESSIONS_DIR = "hook_sessions"
_RETENTION_SECONDS = 14 * 24 * 3600
_SWEEP_INTERVAL_SECONDS = 3600
_SWEEP_MARKER = ".last_sweep"
_REPR_CHARS = 80

# Events whose matcher is tested against the tool name.
_TOOL_EVENTS = frozenset({"PreToolUse", "PostToolUse", "PostToolUseFailure", "PermissionRequest"})
# Events whose entries' plain stdout is context for the model.
_CONTEXT_EVENTS = frozenset({"SessionStart", "UserPromptSubmit"})
_DECISIONS = frozenset({"approve", "allow", "block"})
_PERMISSION_DECISIONS = frozenset({"allow", "ask", "deny"})
# Events on which an entry D7 does not let run is a refusal; on the others it is skipped.
_TRUST_REFUSING_EVENTS = frozenset({"PreToolUse", "UserPromptSubmit", "PermissionRequest"})
# The program names and module paths ``li`` runs as, followed by ``hooks run``.
_DISPATCHER_PROGRAMS = frozenset({"li", "lionhub.serve.cli", "lionhub.serve.cli.main"})
# The options of ``li hooks run`` that take a value.
_VALUE_OPTIONS = ("--harness", "--cwd", "--deadline")
# How long a dispatch waits for the lock on a session's window record: a short share of the time
# left, so a lock held elsewhere costs the record (P7) and never the answer.
_LOCK_WAIT_SECONDS = 1.0
_LOCK_POLL_SECONDS = 0.01


class _DispatchError(Exception):
    """The dispatcher could not decide for its entries: its own failure."""


class _ArgumentError(Exception):
    """An argument on the command line cannot be used."""


class _RunParser(argparse.ArgumentParser):
    """Raises on a bad argument, where argparse would exit 2, so the exit contract holds."""

    def error(self, message: str) -> NoReturn:
        raise _ArgumentError(message)


@dataclass(frozen=True, slots=True)
class DispatchResult:
    """The answer to one hook event: the exit code, and the text for stdout and for stderr."""

    exit_code: int
    stdout: str = ""
    stderr: str = ""


@dataclass(frozen=True, slots=True)
class _Entry:
    """One ``hooks_external`` entry as the dispatcher runs it."""

    event: str
    matcher: str | None
    command: tuple[str, ...]
    timeout: float
    source: str | None
    on_failure: str

    @property
    def label(self) -> str:
        """The entry as a message names it: its event, the file name of its program, its matcher.

        Later arguments are left out: one can carry a value, such as a token, that no line on
        stderr may print (P1).
        """
        program = self.command[0] if self.command else ""
        name = Path(program).name or program
        if len(name) > _REPR_CHARS:
            name = name[:_REPR_CHARS] + "…"
        return f"{self.event} entry {name!r} (matcher {self.matcher or '*'!r})"

    @property
    def claim_key(self) -> str:
        """The key of the entry in a window record: a digest of its event, matcher, argv, source."""
        identity = [self.event, self.matcher, list(self.command), self.source]
        return hashlib.sha256(json.dumps(identity).encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class _Outcome:
    """How one entry answered, read with the harness's rules.

    ``kind`` is ``answered`` (the chain goes on), ``failed`` (the entry could not answer: its
    ``on_failure`` decides), ``untrusted`` (D7 did not let it run: the event decides, never
    ``on_failure``), ``refused_exit2`` (exit 2, ``stderr`` is the reason),
    ``relayed`` (a JSON refusal or ``continue: false``, passed on as ``data``) or
    ``refused_value`` (a decision refused with an entry-specific diagnostic).
    """

    kind: str
    reason: str = ""
    stderr: str = ""
    data: dict[str, Any] | None = None
    plain: str = ""


def add_run_arguments(parser: argparse.ArgumentParser) -> None:
    """Add the arguments of ``li hooks run`` to *parser*."""
    parser.add_argument(
        "event",
        help=(
            "The hook event the harness is running, such as PreToolUse, Stop or SessionStart. "
            "Every event the harness sends is accepted."
        ),
    )
    parser.add_argument(
        "--harness",
        required=True,
        choices=HARNESSES,
        help=(
            "The harness running this command: claude for Claude Code, codex for Codex. Each "
            "entry sees it as LIONAGI_HOOK_HARNESS."
        ),
    )
    parser.add_argument(
        "--cwd",
        default=None,
        help=(
            "Project directory whose settings are read. Defaults to the cwd field of the "
            "envelope on stdin."
        ),
    )
    parser.add_argument(
        "--deadline",
        type=float,
        default=DEFAULT_DEADLINE_SECONDS,
        help=(
            "Seconds the whole dispatch may take (default 50). Set it below the harness's own "
            "timeout for the command. An entry that has not started when it passes fails under "
            "its own on_failure."
        ),
    )


def run_hooks_dispatch(
    argv: Sequence[str],
    *,
    stdin: BinaryIO | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    """``li hooks run``: parse *argv*, read the envelope, dispatch, and write the answer.

    Returns the exit code. Arguments are parsed here rather than by the ``li`` parser, so an
    argument error is answered by the dispatcher's exit contract and never by argparse's exit 2.
    """
    argv = list(argv)
    hint = _event_hint(argv)
    out = stdout if stdout is not None else sys.stdout
    err = stderr if stderr is not None else sys.stderr
    try:
        parser = _RunParser(
            prog="li hooks run",
            description=(
                "Answer one Claude Code or Codex hook event with the hooks_external entries "
                "registered for it. Reads the harness's JSON envelope on stdin."
            ),
        )
        add_run_arguments(parser)
        try:
            args = parser.parse_args(argv)
        except SystemExit as exc:  # --help printed its text
            return exc.code if isinstance(exc.code, int) else 0
        except _ArgumentError as exc:
            result = _own_failure(hint, f"bad arguments: {exc}")
        else:
            hint = args.event
            result = _answer_from_stdin(args, stdin)
    except BaseException as exc:  # noqa: BLE001 -- the exit contract holds for every failure
        result = _own_failure(hint, f"internal error ({type(exc).__name__})")
    try:
        if result.stdout:
            out.write(result.stdout + "\n")
            out.flush()
        if result.stderr:
            err.write(result.stderr)
            err.flush()
    except BaseException:  # noqa: BLE001 -- an answer that cannot be written is not an allow
        return 2 if hint == "PreToolUse" else 1
    return result.exit_code


def _event_hint(argv: Sequence[str]) -> str:
    """The event positional of *argv*, read before parsing so that an argument error is answered
    by that event's exit contract. An option's value is never taken for the event."""
    takes_value = False
    for index, arg in enumerate(argv):
        if takes_value:
            takes_value = False
            continue
        if arg == "--":
            return argv[index + 1] if index + 1 < len(argv) else ""
        if arg.startswith("-") and arg != "-":
            name, has_value, _ = arg.partition("=")
            # argparse also accepts a prefix of a long option, so a prefix takes a value too.
            takes_value = (
                not has_value
                and len(name) > 2
                and any(option.startswith(name) for option in _VALUE_OPTIONS)
            )
            continue
        return arg
    return ""


def _answer_from_stdin(args: argparse.Namespace, stdin: BinaryIO | None) -> DispatchResult:
    if not math.isfinite(args.deadline) or args.deadline <= 0:
        return _own_failure(
            args.event, "bad arguments: --deadline must be a positive number of seconds"
        )
    source = stdin if stdin is not None else sys.stdin.buffer
    try:
        envelope_bytes = source.read()
    except BaseException as exc:  # noqa: BLE001 -- answered by the exit contract
        return _own_failure(args.event, f"stdin could not be read ({type(exc).__name__})")
    return dispatch(
        event=args.event,
        harness=args.harness,
        envelope_bytes=envelope_bytes,
        cwd=args.cwd,
        deadline=args.deadline,
    )


def dispatch(
    *,
    event: str,
    harness: str,
    envelope_bytes: bytes,
    cwd: str | None = None,
    deadline: float = DEFAULT_DEADLINE_SECONDS,
) -> DispatchResult:
    """Answer one hook *event* for *harness* from the ``hooks_external`` registry.

    *envelope_bytes* is the envelope as the harness sent it. *cwd*, when given, is the project
    directory in place of the envelope's ``cwd``. *deadline* bounds the whole dispatch in seconds.
    Never raises: the dispatcher's own failure is an answer too. Started from an entry of its own
    dispatch for the same session (``NESTED_ENV`` holds that session id's SHA-256), it answers
    nothing and runs no entry. Started from an entry of a dispatch whose envelope had no session
    id, with none in its own envelope either, it runs no entry and answers its own failure.
    """
    if harness not in HARNESSES:
        return _own_failure(event, f"bad arguments: unknown harness {harness!r}")
    if not math.isfinite(deadline) or deadline <= 0:
        return _own_failure(event, "bad arguments: the deadline must be a positive number")
    try:
        return asyncio.run(_dispatch(event, harness, envelope_bytes, cwd, deadline))
    except _DispatchError as exc:
        return _own_failure(event, str(exc))
    except BaseException as exc:  # noqa: BLE001 -- the exit contract holds for every failure
        return _own_failure(event, f"internal error ({type(exc).__name__})")


async def _dispatch(
    event: str, harness: str, envelope_bytes: bytes, cwd: str | None, deadline: float
) -> DispatchResult:
    started = time.monotonic()
    try:
        envelope = json.loads(envelope_bytes)
    except ValueError as exc:
        raise _DispatchError("the envelope on stdin is not JSON") from exc
    if not isinstance(envelope, dict):
        raise _DispatchError("the envelope on stdin is not a JSON object")

    session_id = envelope.get("session_id")
    session_digest = (
        hashlib.sha256(session_id.encode()).hexdigest()
        if isinstance(session_id, str) and session_id
        else None
    )
    mark = os.environ.get(NESTED_ENV)
    if session_digest is not None and mark == session_digest:
        # The dispatcher inside its own dispatch for this session: answering would run the
        # registry again, one level deeper each time.
        return DispatchResult(0, "", _NESTED_LINE)
    if session_digest is None and mark == _NO_SESSION_MARK:
        raise _DispatchError(
            f"started from a hook entry of a dispatch whose envelope had no session id "
            f"({NESTED_ENV}), and this envelope has none either, so it cannot be told from "
            "that dispatch and runs no entry"
        )

    # A path taken from the envelope is envelope content, so no line on stderr names it (P1).
    name_path = bool(cwd)
    project_dir = cwd or envelope.get("cwd")
    if not isinstance(project_dir, str) or not project_dir:
        project_dir = os.getcwd()
        name_path = True
    if not os.path.isdir(project_dir):
        named = f" ({cwd})" if cwd else ""
        raise _DispatchError(f"the project directory is not a directory{named}")

    entries, notes = _load_entries(project_dir, name_path=name_path)
    selected = _select(entries, event, envelope)

    def time_left() -> float:
        return deadline - (time.monotonic() - started)

    windows: _Windows | None
    try:
        windows = _Windows.open(
            session_id if isinstance(session_id, str) else None,
            event=event,
            envelope=envelope,
            harness=harness,
            wait=_lock_wait(time_left()),
        )
    except OSError as exc:
        # The record never costs a refusal or a tool call: entries run as the first in their
        # window, so a delivery is repeated rather than dropped.
        windows = None
        notes.append(_window_fault(exc))

    payload = envelope_bytes
    current = envelope
    updated_input: dict[str, Any] | None = None
    answered: list[tuple[_Entry, _Outcome]] = []
    for entry in selected:
        key = entry.claim_key
        first, window, claimed = True, "", False
        remaining = time_left()
        if remaining > 0 and windows is not None:
            try:
                first, index = windows.claim(key, wait=_lock_wait(remaining))
            except OSError as exc:
                windows = None
                notes.append(_window_fault(exc))
            else:
                window, claimed = str(index), first
            # Waiting for the record's lock spends the dispatch's time, so it is read again.
            remaining = time_left()
        if remaining <= 0:
            if claimed and windows is not None:
                _withdraw(windows, entry, 0.0, notes)
            refusal = _not_started(event, entry, deadline, project_dir, notes)
            if refusal is not None:
                return refusal
            continue

        extra_env = {
            "LIONAGI_HOOK_HARNESS": harness,
            "LIONAGI_HOOK_WINDOW": window,
            "LIONAGI_HOOK_FIRST_IN_WINDOW": "1" if first else "0",
            NESTED_ENV: session_digest if session_digest is not None else _NO_SESSION_MARK,
        }
        outcome = await _run_entry(
            entry, payload, project_dir, min(entry.timeout, remaining), extra_env, event
        )

        if outcome.kind in ("failed", "untrusted") and claimed and windows is not None:
            # The delivery did not happen, so the next envelope tries it as the first again.
            _withdraw(windows, entry, _lock_wait(time_left()), notes)
        if outcome.kind == "untrusted":
            # D7 holds in this direction whatever the entry's on_failure says: an unapproved
            # guard refuses where the event can refuse, and is skipped and named elsewhere.
            reason = _not_run(entry, outcome.reason)
            if event in _TRUST_REFUSING_EVENTS:
                return _refuse(event, reason, notes)
            notes.append(reason)
            continue
        if outcome.kind == "failed":
            if entry.on_failure == "block":
                return _refuse(event, _blocked(entry, outcome.reason), notes)
            notes.append(_skipped(entry, outcome.reason))
            continue
        if outcome.kind == "refused_exit2":
            reason = outcome.stderr if outcome.stderr.strip() else f"{entry.label} refused\n"
            return DispatchResult(2, "", _lines(notes) + reason)
        if outcome.kind == "relayed":
            return DispatchResult(0, json.dumps(outcome.data), _lines(notes))
        if outcome.kind == "refused_value":
            return _refuse(event, f"{_PREFIX}: {entry.label} {outcome.reason}", notes)

        answered.append((entry, outcome))
        new_input = _updated_input(outcome, event)
        if new_input is not None:
            # Later entries see the envelope with tool_input replaced and every other field kept.
            updated_input = new_input
            current = {**current, "tool_input": new_input}
            payload = json.dumps(current).encode()

    return DispatchResult(0, _merge(event, answered, updated_input), _lines(notes))


def _withdraw(windows: _Windows, entry: _Entry, wait: float, notes: list[str]) -> None:
    """Withdraw *entry*'s claim, naming the fault when the record cannot be changed."""
    try:
        windows.withdraw(entry.claim_key, wait=wait)
    except OSError as exc:
        notes.append(f"{_PREFIX}: the window claim of {entry.label} stays: {exc}")


def _not_started(
    event: str, entry: _Entry, deadline: float, cwd: str, notes: list[str]
) -> DispatchResult | None:
    """An entry the deadline left unstarted: the refusal it is, or ``None`` when it is skipped.

    D7 is read first, as it is for an entry that runs (P3): an imported entry that is untrusted,
    or whose executable changed, is a refusal where the event can refuse and is skipped elsewhere,
    whatever its ``on_failure``. Only an entry D7 lets run falls to its ``on_failure`` (P5).
    """
    bound, untrusted = _bind(entry, cwd)
    if bound is not None:
        shutil.rmtree(bound.private_dir, ignore_errors=True)
    if untrusted is not None:
        reason = _not_run(entry, untrusted)
        if event in _TRUST_REFUSING_EVENTS:
            return _refuse(event, reason, notes)
        notes.append(reason)
        return None
    reason = f"the dispatch deadline of {deadline:g}s passed before it started"
    if entry.on_failure == "block":
        return _refuse(event, _blocked(entry, reason), notes)
    notes.append(_skipped(entry, reason))
    return None


def _select(entries: list[_Entry], event: str, envelope: dict[str, Any]) -> list[_Entry]:
    """The entries for *event* whose matcher admits the event's subject, in merge order."""
    from lionhub.hooks.external import match_hook

    if event in _TOOL_EVENTS:
        key: str | None = "tool_name"
    elif event == "SessionStart":
        key = "source"
    elif event == "PreCompact":
        key = "trigger"
    else:
        key = None
    subject = envelope.get(key) if key else None
    if key and not isinstance(subject, str):
        subject = ""
    try:
        return [
            entry
            for entry in entries
            if entry.event == event and (key is None or match_hook(entry.matcher, subject))
        ]
    except re.error as exc:
        raise _DispatchError(f"a matcher is not a valid pattern: {exc}") from exc


def _load_entries(project_dir: str, *, name_path: bool) -> tuple[list[_Entry], list[str]]:
    """The registry's entries in merge order, global then project, and the notes for stderr.

    The project layer contributes only under a trust record that names its resolved path and
    the SHA-256 of its content. Otherwise it is left out whole and named once. Unless
    *name_path*, the project directory came from the envelope, and no line names a path in it.
    """
    import yaml

    from lionagi._errors import ConfigurationError
    from lionagi.settings import find_project_settings_file, load_global_settings_layer
    from lionhub.hooks.external import ExternalHookConfigError

    try:
        global_layer = load_global_settings_layer()
        if not isinstance(global_layer, dict):
            raise _DispatchError("the user settings file does not hold a mapping")
        entries = _entries_in(global_layer)
    except (ConfigurationError, OSError) as exc:
        raise _DispatchError(f"the hook settings could not be read: {exc}") from exc
    except (ExternalHookConfigError, yaml.YAMLError) as exc:
        raise _DispatchError(f"the hook settings could not be read: {settings_fault(exc)}") from exc
    notes: list[str] = []
    try:
        candidate = find_project_settings_file(project_dir)
    except ConfigurationError as exc:
        raise _DispatchError(
            f"the hook settings could not be read: {_detail(exc, name_path)}"
        ) from exc
    except OSError as exc:
        # The repository holds the entry the search could not follow (a link to nothing or to
        # a file), so its layer is left out as an unreadable file is, and the session goes on.
        shown = project_dir if name_path else "of the session's directory"
        notes.append(
            f"{_PREFIX}: the project settings {shown} are left out: {_detail(exc, name_path)}"
        )
        candidate = None

    if candidate is not None:
        shown = str(candidate) if name_path else "of the session's directory"
        layer, note = _trusted_project_layer(
            candidate,
            global_layer.get("trusted_hook_settings"),
            shown=shown,
            name_path=name_path,
        )
        if note:
            notes.append(note)
        if layer is not None:
            try:
                entries.extend(_entries_in(layer))
            except ExternalHookConfigError as exc:
                raise _DispatchError(
                    f"the trusted project settings {shown} could not be read: {settings_fault(exc)}"
                ) from exc
    return entries, notes


def _detail(exc: BaseException, name_path: bool) -> str:
    """*exc* as a line may print it: its text names paths, so only its kind unless *name_path*."""
    if name_path:
        return str(exc)
    return f"{type(exc).__name__}; name the directory with --cwd to see the reason"


def settings_fault(exc: BaseException) -> str:
    """*exc*, raised reading the ``hooks_external`` entries of a settings file, as a line may
    print it.

    The text of a YAML error or an ``ExternalHookConfigError`` quotes the value it stopped on,
    and an entry's argv can carry a token, so only the error's kind and where it is are
    printed: the line and column of a YAML error, the ``hooks_external`` key of an entry error.
    """
    mark = getattr(exc, "problem_mark", None)
    if mark is not None:
        return f"{type(exc).__name__} at line {mark.line + 1}, column {mark.column + 1}"
    where = str(exc).split(":", 1)[0]
    if where.startswith("hooks_external"):
        return f"{type(exc).__name__} in {where}"
    return type(exc).__name__


def _entries_in(layer: Mapping[str, Any]) -> list[_Entry]:
    block = layer.get("hooks_external")
    if not block:
        return []
    from lionhub.agent.settings import parse_external_hooks

    return [
        _Entry(
            event=parsed["event"],
            matcher=parsed["matcher"],
            command=tuple(parsed["command"]),
            timeout=parsed["timeout"],
            source=parsed["source"],
            on_failure=parsed["on_failure"],
        )
        for parsed in parse_external_hooks(block, direction="harness")
    ]


def is_dispatcher_command(command: object) -> bool:
    """Whether *command*, a string or an argv list as a harness's settings hold it, runs
    ``li hooks run``.

    ``li hooks import`` refuses such an entry: imported, the dispatcher would become an entry of
    its own registry. A string is split into words the way a shell splits them, so the
    ``li hooks run PreToolUse --harness claude || exit 2`` form is recognised too.
    """
    if isinstance(command, str):
        try:
            tokens = shlex.split(command)
        except ValueError:
            tokens = command.split()
    elif isinstance(command, (list, tuple)) and all(isinstance(arg, str) for arg in command):
        tokens = list(command)
    else:
        return False
    return any(
        tokens[index + 1 : index + 3] == ["hooks", "run"]
        and Path(tokens[index]).name in _DISPATCHER_PROGRAMS
        for index in range(len(tokens) - 2)
    )


def project_settings_record(path: str | Path) -> dict[str, str]:
    """The trust record of the project settings file at *path*.

    It holds the file's resolved path and the SHA-256 of its content, read the way
    ``li hooks run`` reads the file. ``li hooks trust --project`` keeps it in the user settings
    under ``trusted_hook_settings``.

    Raises:
        OSError: the file cannot be read, or is not a regular file.
    """
    resolved, data = _read_project_file(Path(path))
    return {"path": resolved, "sha256": hashlib.sha256(data).hexdigest()}


def _read_project_file(path: Path) -> tuple[str, bytes]:
    resolved = os.path.realpath(path)
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(f"{path} is not a regular file")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            data = stream.read()
    finally:
        os.close(fd)
    return resolved, data


def _trusted_project_layer(
    candidate: Path, records: Any, *, shown: str, name_path: bool
) -> tuple[dict[str, Any] | None, str]:
    """The project layer when a trust record names it, else ``None`` and the note naming it.

    A project file that cannot be read is left out the same way, so a repository a session
    opens can neither run code nor block the session through its settings file. Lines name the
    file as *shown*, and print a failure's text only when *name_path*.
    """
    import yaml

    from lionagi._errors import ConfigurationError
    from lionagi._lionagi_dir_trust import UntrustedLionagiDirError
    from lionagi.settings import check_project_settings_file

    left_out = f"{_PREFIX}: the project settings {shown} are left out"
    try:
        # The same refusals the settings loader applies to this file (ADR-0095, ADR-0088).
        check_project_settings_file(candidate)
        resolved, data = _read_project_file(candidate)
    except (ConfigurationError, UntrustedLionagiDirError, OSError) as exc:
        return None, f"{left_out}: {_detail(exc, name_path)}"
    digest = hashlib.sha256(data).hexdigest()
    trusted = isinstance(records, list) and any(
        isinstance(record, dict)
        and record.get("path") == resolved
        and record.get("sha256") == digest
        for record in records
    )
    if not trusted:
        return None, (
            f"{left_out}: no trust record names this file with this content. Run "
            "`li hooks trust --project` to let harness sessions run its hooks_external entries."
        )
    try:
        layer = yaml.safe_load(data) or {}
    except yaml.YAMLError as exc:
        raise _DispatchError(
            f"the trusted project settings {shown} could not be read: {settings_fault(exc)}"
        ) from exc
    if not isinstance(layer, dict):
        raise _DispatchError(f"the trusted project settings {shown} do not hold a mapping")
    return layer, ""


async def _run_entry(
    entry: _Entry,
    envelope_bytes: bytes,
    cwd: str,
    timeout: float,
    extra_env: Mapping[str, str],
    event: str,
) -> _Outcome:
    """Run *entry* through the D4 adapter's process runner and read its answer."""
    from lionhub.hooks.external import _HookTimeoutError, _run_hook_process

    command = list(entry.command)
    bound, untrusted = _bind(entry, cwd)
    if untrusted is not None:
        return _Outcome("untrusted", reason=untrusted)
    try:
        returncode, stdout, stderr = await _run_hook_process(
            command, bound, cwd, envelope_bytes, timeout, extra_env=extra_env
        )
    except _HookTimeoutError:
        return _Outcome("failed", reason=f"it timed out after {timeout:g}s")
    except Exception as exc:  # noqa: BLE001 -- a spawn or pipe error is this entry's failure
        return _Outcome("failed", reason=f"it could not run: {exc}")
    finally:
        if bound is not None:
            shutil.rmtree(bound.private_dir, ignore_errors=True)
    return _read_answer(
        returncode,
        stdout.data,
        stdout.truncated,
        stderr.data,
        event,
        extra_env["LIONAGI_HOOK_HARNESS"],
    )


def _bind(entry: _Entry, cwd: str) -> tuple[Any, str | None]:
    """D7 for *entry*: ``(private copy, None)`` for an imported entry its approval lets run,
    ``(None, reason)`` for one it does not, and ``(None, None)`` for a hand-written entry.

    An imported entry runs only from the private copy whose content matched its approval; the
    caller removes that copy.
    """
    if not entry.source:
        return None, None
    from lionhub.hooks.external import _prepare_trusted_execution

    bound, reason = _prepare_trusted_execution(list(entry.command), source=entry.source, cwd=cwd)
    if bound is not None:
        return bound, None
    if "different executable" in reason:
        why = "it resolves to a different executable than the one approved"
    else:
        why = "it is untrusted"
    return None, f"{why}; run `li hooks trust` to approve it"


def _read_answer(
    returncode: int, stdout: bytes, truncated: bool, stderr: bytes, event: str, harness: str
) -> _Outcome:
    """Read an entry's exit code and output with the harness's rules for *event*."""
    from lionhub.hooks.external import _MAX_STDOUT_BYTES

    if returncode == 2 and event != "PermissionRequest":
        return _Outcome("refused_exit2", stderr=stderr.decode(errors="replace"))
    if returncode not in (0, 2):
        return _Outcome("failed", reason=f"it exited {returncode}")
    if truncated:
        if returncode == 2:
            return _Outcome("refused_value", reason="refused the permission request")
        return _Outcome(
            "failed", reason=f"it printed more than the {_MAX_STDOUT_BYTES} bytes of stdout read"
        )
    text = stdout.decode(errors="replace")
    try:
        data = json.loads(text) if text.strip() else None
    except ValueError:
        data = None
    if event == "PermissionRequest":
        return _permission_request(
            data if isinstance(data, dict) else {}, harness, exit_two=returncode == 2
        )
    if not isinstance(data, dict):
        return _Outcome("answered", plain=text)
    return _judge(data)


def _permission_update(value: Any) -> bool:
    """Check the complete Claude Code operation before forwarding the grant unchanged."""
    if not isinstance(value, dict) or value.get("destination") not in (
        "session",
        "localSettings",
        "projectSettings",
        "userSettings",
    ):
        return False
    operation = value.get("type")
    if operation in ("addRules", "replaceRules", "removeRules"):
        return (
            value.keys() == {"type", "destination", "behavior", "rules"}
            and value["behavior"] in ("allow", "deny", "ask")
            and isinstance(value["rules"], list)
            and all(
                isinstance(rule, dict)
                and rule.keys() <= {"toolName", "ruleContent"}
                and isinstance(rule.get("toolName"), str)
                and isinstance(rule.get("ruleContent", ""), str)
                for rule in value["rules"]
            )
        )
    if operation in ("addDirectories", "removeDirectories"):
        return (
            value.keys() == {"type", "destination", "directories"}
            and isinstance(value["directories"], list)
            and all(isinstance(path, str) for path in value["directories"])
        )
    return (
        operation == "setMode"
        and value.keys() == {"type", "destination", "mode"}
        and value["mode"]
        in (
            "default",
            "auto",
            "acceptEdits",
            "dontAsk",
            "bypassPermissions",
            "plan",
            "manual",
        )
    )


def _allowed_request(choice: dict[str, Any], harness: str) -> bool:
    if harness != "claude":
        return choice.keys() == {"behavior"}
    updates = choice.get("updatedPermissions", [])
    return (
        choice.keys() <= {"behavior", "updatedInput", "updatedPermissions"}
        and isinstance(choice.get("updatedInput", {}), dict)
        and isinstance(updates, list)
        and all(_permission_update(item) for item in updates)
    )


def _request_deny(message: object = None, interrupt: object = None) -> dict[str, Any]:
    decision: dict[str, Any] = {"behavior": "deny"}
    if isinstance(message, str):
        decision["message"] = message
    if isinstance(interrupt, bool):
        decision["interrupt"] = interrupt
    return {"hookSpecificOutput": {"hookEventName": "PermissionRequest", "decision": decision}}


def _permission_request(data: dict[str, Any], harness: str, *, exit_two: bool) -> _Outcome:
    """A malformed grant cannot be weakened to an unconditional allow (ADR-0048 P6)."""
    specific = data.get("hookSpecificOutput", {})
    if (
        not isinstance(specific, dict)
        or specific.get("hookEventName", "PermissionRequest") != "PermissionRequest"
        or "permissionDecision" in specific
        or "permissionDecision" in data
    ):
        return _Outcome("refused_value", reason="answered an invalid PermissionRequest shape")
    choice = specific.get("decision")
    if isinstance(choice, dict) and choice.get("behavior") == "deny":
        interrupt = choice.get("interrupt") if harness == "claude" else None
        return _Outcome("relayed", data=_request_deny(choice.get("message"), interrupt))
    if exit_two or data.get("continue") is False or data.get("decision") == "block":
        return _Outcome("refused_value", reason="refused the permission request")
    if data.get("decision") not in (None, "allow", "approve") or (
        "decision" in specific
        and (
            any(
                key in source
                for key in ("updatedInput", "updatedPermissions")
                for source in (specific, data)
            )
            or not isinstance(choice, dict)
            or choice.get("behavior") != "allow"
            or not _allowed_request(choice, harness)
        )
    ):
        return _Outcome("refused_value", reason="answered an invalid PermissionRequest decision")
    return _Outcome("answered", data=data)


def _judge(data: dict[str, Any]) -> _Outcome:
    """Classify an answer on events other than PermissionRequest."""
    if data.get("continue") is False:
        return _Outcome("relayed", data=data)
    decision = data.get("decision")
    if decision is not None:
        if not isinstance(decision, str) or decision not in _DECISIONS:
            return _Outcome(
                "refused_value",
                reason=f"answered decision {_short(decision)}, which is not block, approve or allow",
            )
        if decision == "block":
            return _Outcome("relayed", data=data)
    specific = data.get("hookSpecificOutput")
    if specific is None:
        return _Outcome("answered", data=data)
    if not isinstance(specific, dict):
        return _Outcome("failed", reason="it answered a hookSpecificOutput that is not an object")
    if "permissionDecision" in specific:
        permission = specific["permissionDecision"]
        if not isinstance(permission, str) or permission not in _PERMISSION_DECISIONS:
            return _Outcome(
                "refused_value",
                reason=(
                    f"answered permissionDecision {_short(permission)}, which is not allow, "
                    "ask or deny"
                ),
            )
        if permission == "deny":
            return _Outcome("relayed", data=data)
    return _Outcome("answered", data=data)


def _short(value: Any) -> str:
    text = repr(value)
    return text if len(text) <= _REPR_CHARS else text[:_REPR_CHARS] + "…"


def _specific(outcome: _Outcome) -> dict[str, Any]:
    data = outcome.data or {}
    specific = data.get("hookSpecificOutput")
    return specific if isinstance(specific, dict) else {}


def _updated_input(outcome: _Outcome, event: str) -> dict[str, Any] | None:
    specific = _specific(outcome)
    if event == "PermissionRequest":
        # Only a validated allow can reach the merge with a decision on this event.
        specific = specific.get("decision", {})
    updated = specific.get("updatedInput")
    return updated if isinstance(updated, dict) else None


def _merge(
    event: str, answered: list[tuple[_Entry, _Outcome]], updated_input: dict[str, Any] | None
) -> str:
    """One answer for the entries that answered without refusing.

    On ``PreToolUse`` an ask outranks an allow, and an allow carries the last ``updatedInput``.
    On ``PermissionRequest`` the last allowing entry's decision is the answer, and it carries the
    last ``updatedInput`` an allowing entry gave when it names none itself.
    Context is joined in entry order up to the cap, ``systemMessage`` is joined, and
    ``suppressOutput`` is set when any entry set it.
    """
    asks: list[str] = []
    allows: list[str] = []
    contexts: list[tuple[str, str]] = []
    messages: list[str] = []
    suppress = False
    granted: dict[str, Any] | None = None
    for entry, outcome in answered:
        specific = _specific(outcome)
        choice = specific.get("decision")
        if event == "PermissionRequest" and isinstance(choice, dict):
            granted = choice
        permission = specific.get("permissionDecision")
        reason = specific.get("permissionDecisionReason")
        reason = reason if isinstance(reason, str) else ""
        if permission == "ask":
            asks.append(reason)
        elif permission == "allow":
            allows.append(reason)
        context = specific.get("additionalContext")
        if isinstance(context, str) and context:
            contexts.append((entry.label, context))
        if outcome.plain.strip() and event in _CONTEXT_EVENTS:
            contexts.append((entry.label, outcome.plain.rstrip()))
        data = outcome.data or {}
        message = data.get("systemMessage")
        if isinstance(message, str) and message:
            messages.append(message)
        if data.get("suppressOutput") is True:
            suppress = True

    specific_out: dict[str, Any] = {}
    if event == "PreToolUse":
        if asks:
            specific_out["permissionDecision"] = "ask"
            joined = "; ".join(reason for reason in asks if reason)
        elif allows:
            specific_out["permissionDecision"] = "allow"
            joined = "; ".join(reason for reason in allows if reason)
            if updated_input is not None:
                specific_out["updatedInput"] = updated_input
        else:
            joined = ""
        if joined:
            specific_out["permissionDecisionReason"] = joined
    if event == "PermissionRequest" and granted is not None:
        if updated_input is not None:
            granted = {**granted, "updatedInput": updated_input}
        specific_out["decision"] = granted
    if contexts:
        specific_out["additionalContext"] = _join_context(contexts)

    answer: dict[str, Any] = {}
    if specific_out:
        answer["hookSpecificOutput"] = {"hookEventName": event, **specific_out}
    if messages:
        answer["systemMessage"] = "\n".join(messages)
    if suppress:
        answer["suppressOutput"] = True
    return json.dumps(answer) if answer else ""


def _join_context(parts: list[tuple[str, str]]) -> str:
    """Join context contributions in order; whole ones past the cap are dropped from the end."""
    kept: list[str] = []
    size = 0
    for index, (_, text) in enumerate(parts):
        added = len(text.encode()) + (1 if kept else 0)
        if size + added > _CONTEXT_CAP_BYTES:
            dropped = ", ".join(label for label, _ in parts[index:])
            kept.append(
                f"[{_PREFIX}: the context of {dropped} was left out: the joined context is "
                f"capped at {_CONTEXT_CAP_BYTES} bytes]"
            )
            break
        kept.append(text)
        size += added
    return "\n".join(kept)


def _permission(decision: str, reason: str) -> str:
    return json.dumps(
        {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": decision,
                "permissionDecisionReason": reason,
            }
        }
    )


def _deny(reason: str) -> str:
    return _permission("deny", reason)


def _lines(notes: list[str]) -> str:
    return "".join(f"{note}\n" for note in notes)


def _window_fault(exc: OSError) -> str:
    return (
        f"{_PREFIX}: the session's window record could not be kept, so entries run as the first "
        f"in their window: {exc}"
    )


def _not_run(entry: _Entry, reason: str) -> str:
    return f"{_PREFIX}: {entry.label} was not run: {reason}"


def _skipped(entry: _Entry, reason: str) -> str:
    return f"{_PREFIX}: skipped {entry.label}: {reason}"


def _blocked(entry: _Entry, reason: str) -> str:
    return f"{_PREFIX}: {entry.label} declares on_failure: block, and failed: {reason}"


def _refuse(event: str, reason: str, notes: list[str]) -> DispatchResult:
    """Give entry refusals the decision shape of their event."""
    if event == "PermissionRequest":
        return DispatchResult(0, json.dumps(_request_deny(reason)), _lines(notes))
    if event == "PreToolUse":
        return DispatchResult(0, _deny(reason), _lines(notes))
    return DispatchResult(2, "", _lines([*notes, reason]))


def _own_failure(event: str, reason: str) -> DispatchResult:
    """The dispatcher's own failure: a deny on PreToolUse (unless failing open), else exit 1."""
    line = f"{_PREFIX}: the dispatch failed: {reason}\n"
    if event == "PreToolUse":
        if os.environ.get(FAIL_OPEN_ENV) == "1":
            return DispatchResult(
                0,
                "",
                line
                + f"{_PREFIX}: {FAIL_OPEN_ENV}=1, so no decision is answered and the harness's "
                "own permission flow applies\n",
            )
        return DispatchResult(0, _deny(f"lionagi hook dispatch failed: {reason}"), line)
    return DispatchResult(1, "", line)


# --- Once per context window -------------------------------------------------------------


def _lionagi_home() -> Path:
    from lionagi.settings import user_settings_path

    return user_settings_path(check=False).parent


def _opens_window(envelope: Mapping[str, Any], harness: str) -> bool:
    """Whether a ``SessionStart`` envelope opens the session's next context window."""
    if envelope.get("source") in ("compact", "clear"):
        return True
    # Codex does not say why a session started; each of its SessionStart events opens a window.
    return harness == "codex" and "source" not in envelope


def _lock_wait(remaining: float) -> float:
    """How long to wait for the record's lock with *remaining* seconds of the dispatch left."""
    return max(0.0, min(_LOCK_WAIT_SECONDS, remaining / 4))


def _lock(fd: int, wait: float) -> None:
    """Take the exclusive lock on *fd*, trying again until *wait* seconds have passed.

    Raises:
        TimeoutError: another descriptor still held the lock when *wait* ran out. It is an
            ``OSError``, so the caller answers it as a record that cannot be kept (P7).
    """
    give_up = time.monotonic() + wait
    while True:
        try:
            if _fcntl is not None:
                _fcntl.flock(fd, _fcntl.LOCK_EX | _fcntl.LOCK_NB)
            else:  # pragma: no cover - Windows
                import msvcrt

                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            return
        except OSError as exc:
            if exc.errno not in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EACCES):
                raise
        left = give_up - time.monotonic()
        if left <= 0:
            raise TimeoutError(
                f"the lock on the session's window record was held elsewhere past {wait:.2g}s"
            )
        time.sleep(min(_LOCK_POLL_SECONDS, left))


def _unlock(fd: int) -> None:
    if _fcntl is not None:
        _fcntl.flock(fd, _fcntl.LOCK_UN)
        return
    import msvcrt  # pragma: no cover - Windows

    os.lseek(fd, 0, os.SEEK_SET)  # pragma: no cover - Windows
    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)  # pragma: no cover - Windows


def _sweep(directory: Path) -> None:
    """Remove window records untouched for 14 days, at most once an hour."""
    marker = directory / _SWEEP_MARKER
    now = time.time()
    with contextlib.suppress(FileNotFoundError):
        if now - marker.stat().st_mtime < _SWEEP_INTERVAL_SECONDS:
            return
    marker.touch()
    cutoff = now - _RETENTION_SECONDS
    for path in directory.glob("*.json"):
        with contextlib.suppress(OSError):
            if path.stat().st_mtime < cutoff:
                path.unlink()
                path.with_suffix(".lock").unlink(missing_ok=True)


class _Windows:
    """A session's window record: which context window it is in, which entries have run in it.

    One file per session, named by the SHA-256 of the session id, written by temporary file and
    rename under an exclusive lock on a sibling lock file. The lock is held to read and claim,
    never while an entry runs, and is waited for at most *wait* seconds: past that the call
    raises ``TimeoutError``. An envelope without a session id has no record: its window is 0 and
    every entry runs as the first in it.
    """

    def __init__(self, directory: Path | None, digest: str | None) -> None:
        self._dir = directory
        self._digest = digest
        self.index = 0

    @classmethod
    def open(
        cls,
        session_id: str | None,
        *,
        event: str,
        envelope: Mapping[str, Any],
        harness: str,
        wait: float = _LOCK_WAIT_SECONDS,
    ) -> _Windows:
        """Read the session's record, opening window 0 or the next window as the envelope says."""
        if not session_id:
            return cls(None, None)
        directory = _lionagi_home() / _SESSIONS_DIR
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        _sweep(directory)
        windows = cls(directory, hashlib.sha256(session_id.encode()).hexdigest())
        with windows._locked(wait):
            record = windows._read()
            if record is None:
                record = {"window": 0, "claims": []}
                windows._write(record)
            elif event == "SessionStart" and _opens_window(envelope, harness):
                record = {"window": record["window"] + 1, "claims": []}
                windows._write(record)
            else:
                os.utime(windows._path)
            windows.index = record["window"]
        return windows

    @property
    def _path(self) -> Path:
        assert self._dir is not None and self._digest is not None
        return self._dir / f"{self._digest}.json"

    @contextlib.contextmanager
    def _locked(self, wait: float) -> Iterator[None]:
        assert self._dir is not None and self._digest is not None
        fd = os.open(self._dir / f"{self._digest}.lock", os.O_RDWR | os.O_CREAT, 0o600)
        try:
            _lock(fd, wait)
            try:
                yield
            finally:
                _unlock(fd)
        finally:
            os.close(fd)

    def _read(self) -> dict[str, Any] | None:
        try:
            record = json.loads(self._path.read_text())
        except FileNotFoundError:
            return None
        except ValueError:
            return None
        window = record.get("window") if isinstance(record, dict) else None
        claims = record.get("claims") if isinstance(record, dict) else None
        if (
            not isinstance(window, int)
            or isinstance(window, bool)
            or window < 0
            or not isinstance(claims, list)
            or not all(isinstance(claim, str) for claim in claims)
        ):
            return None
        return {"window": window, "claims": claims}

    def _write(self, record: dict[str, Any]) -> None:
        assert self._dir is not None
        fd, temporary = tempfile.mkstemp(dir=self._dir, prefix=".tmp-", suffix=".json")
        try:
            with os.fdopen(fd, "w") as stream:
                json.dump(record, stream)
            os.replace(temporary, self._path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(temporary)
            raise

    def claim(self, key: str, *, wait: float = _LOCK_WAIT_SECONDS) -> tuple[bool, int]:
        """Claim *key* in the current window: ``(first, window)``, first when none claimed it."""
        if self._dir is None:
            return True, self.index
        with self._locked(wait):
            record = self._read() or {"window": self.index, "claims": []}
            if key in record["claims"]:
                return False, record["window"]
            record["claims"].append(key)
            self._write(record)
            return True, record["window"]

    def withdraw(self, key: str, *, wait: float = _LOCK_WAIT_SECONDS) -> None:
        """Withdraw a claim whose entry failed, so the next envelope runs it as the first."""
        if self._dir is None:
            return
        with self._locked(wait):
            record = self._read()
            if record is not None and key in record["claims"]:
                record["claims"].remove(key)
                self._write(record)
