# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Waking a named interactive session when messages arrive, and its loop note (ADR-0143).

``li session watch NAME`` reads the messages addressed to a session from a source, a team
member's inbox or a command that prints them, and runs a delivery command that hands the
session one wake prompt per pass. The watcher never marks a team message read, so the
session's own ``li team receive`` still sees every message.

The cursor moves only after the delivery command exits 0. Before delivering, a pass records
what it is about to deliver; a pass whose delivery failed, or that died after the delivery and
before the commit, leaves that record behind, and the next pass delivers the same messages once
more, marked ``(repeat)``. A message is never dropped, and is repeated only after such a pass:
exactly-once delivery through an outside command is not claimed.

The wake prompt reaches the session as typed input, so it never carries a message's body. It
says how many messages are new, their ids and who sent each; a template may add the subject
or the time. Every field a message's author controls is cut to its first line, stripped of
control, format and separator characters (Unicode Cc, Cf, Zl and Zp) and capped at
``FIELD_CAP`` characters before it is typed.

One watcher holds a session and source at a time. Every pass, ``--once`` included, records a
heartbeat beside the session that ``li monitor`` shows.
"""

from __future__ import annotations

import hashlib
import json
import shlex
import string
import subprocess
import time
import unicodedata
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

__all__ = (
    "DEFAULT_TEMPLATE",
    "DELIVERY_TIMEOUT_SECONDS",
    "FIELD_CAP",
    "WatchSource",
    "build_prompt",
    "clean_field",
    "parse_source",
    "read_note",
    "release_watch",
    "split_command",
    "validate_template",
    "watch_pass",
    "watches_for",
    "write_note",
)

#: How long a read or a delivery command may run before its pass gives up on it.
DELIVERY_TIMEOUT_SECONDS = 30.0
#: The most characters of one message field that a wake types into a session.
FIELD_CAP = 80
#: The wake text for one message unless a template says otherwise: its id and its sender.
DEFAULT_TEMPLATE = "{id} from {from}"

_WATCHES = "interactive_session_watches"
_NOTES = "interactive_session_notes"
_TEMPLATE_FIELDS = ("id", "from", "subject", "at")
_STRIPPED = frozenset({"Cc", "Cf", "Zl", "Zp"})


class _PassError(Exception):
    """A pass that could not read or deliver: reported, and the cursor left where it was."""


def _refusal(kind: str, message: str) -> Exception:
    from lionhub.agent.interactive_sessions import InteractiveSessionError

    return InteractiveSessionError(kind, message)


# ── what a wake types ───────────────────────────────────────────────────────────────────────


def clean_field(value: object) -> str:
    """*value* as text safe to type into a session: its first line, without Cc, Cf, Zl or Zp
    characters, at most ``FIELD_CAP`` characters; ``-`` when nothing is left."""
    text = "" if value is None else str(value)
    lines = text.splitlines()
    first = lines[0] if lines else ""
    kept = "".join(ch for ch in first if unicodedata.category(ch) not in _STRIPPED)
    return kept[:FIELD_CAP] or "-"


def validate_template(template: str) -> str:
    """Return *template* when it names only ``{id}``, ``{from}``, ``{subject}`` and ``{at}``
    as plain fields and its own text has no control, format or separator character."""
    allowed = ", ".join("{" + name + "}" for name in _TEMPLATE_FIELDS)
    refusal = _refusal(
        "invalid_input",
        f"the wake template may name only {allowed}, as plain fields on one line",
    )
    if any(unicodedata.category(ch) in _STRIPPED for ch in template):
        raise refusal
    try:
        parsed = list(string.Formatter().parse(template))
    except ValueError:
        raise refusal from None
    for _literal, field, spec, conversion in parsed:
        if field is None:
            continue
        if field not in _TEMPLATE_FIELDS or spec or conversion:
            raise refusal
    return template


def build_prompt(
    session: str,
    messages: Sequence[Mapping[str, Any]],
    *,
    template: str = DEFAULT_TEMPLATE,
    repeat: bool = False,
) -> str:
    """The one line a pass types into *session* for *messages*, never their bodies."""
    parts = [
        template.format_map({key: clean_field(message.get(key)) for key in _TEMPLATE_FIELDS})
        for message in messages
    ]
    line = f"[inbox] {len(messages)} new for {session}: {', '.join(parts)}"
    return f"{line} (repeat)" if repeat else line


# ── sources ─────────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class WatchSource:
    """Where a watch reads a session's messages.

    ``key`` names the source in the store. A command source is keyed by a digest of its
    argv, so the store never holds the command itself.
    """

    kind: str
    key: str
    team: str | None = None
    member: str | None = None
    read: tuple[str, ...] = ()


def split_command(command: str, flag: str) -> list[str]:
    """*command* split as a shell would split it; it is run without a shell."""
    try:
        argv = shlex.split(command)
    except ValueError as exc:
        raise _refusal("invalid_input", f"{flag} could not be split: {exc}") from None
    if not argv:
        raise _refusal("invalid_input", f"{flag} names no command")
    return argv


def parse_source(spec: str, read: str | None = None) -> WatchSource:
    """``team:TEAM/MEMBER``, or ``command`` with the *read* command that prints messages."""
    if spec == "command":
        if not read:
            raise _refusal("invalid_input", "--source command needs --read COMMAND")
        argv = split_command(read, "--read")
        digest = hashlib.sha256(json.dumps(argv).encode("utf-8")).hexdigest()[:16]
        return WatchSource("command", f"command:{digest}", read=tuple(argv))
    if read is not None:
        raise _refusal("invalid_input", "--read goes with --source command")
    if spec.startswith("team:"):
        team, sep, member = spec[len("team:") :].partition("/")
        if team and sep and member and "/" not in member:
            return WatchSource("team", f"team:{team}/{member}", team=team, member=member)
    raise _refusal(
        "invalid_input", f"{spec!r} is not a source: use team:TEAM/MEMBER, or command with --read"
    )


def _team_messages(source: WatchSource) -> tuple[list[dict[str, Any]], set[str]]:
    """Every message addressed to the member, in the team file's order, and the ids of those
    it has not read. Read under the file's shared lock; nothing is marked read."""
    from lionhub.orchestration.job import AmbiguousIdError
    from lionhub.serve.cli.team import _load_team, _message_targets, _read_by_map

    try:
        data = _load_team(source.team or "")
    except (FileNotFoundError, AmbiguousIdError) as exc:
        raise _PassError(f"team {source.team!r}: {exc}") from None
    addressed: list[dict[str, Any]] = []
    unread: set[str] = set()
    for msg in data.get("messages", []):
        targets = _message_targets(msg)
        if targets != ["*"] and source.member not in targets:
            continue
        record = {
            "id": str(msg.get("id")),
            "at": str(msg.get("timestamp") or ""),
            "from": msg.get("from"),
            "subject": None,
        }
        addressed.append(record)
        if source.member not in _read_by_map(msg.get("read_by")):
            unread.add(record["id"])
    return addressed, unread


def _command_messages(source: WatchSource, timeout: float) -> tuple[list[dict[str, Any]], set[str]]:
    """The messages the read command prints, one JSON object per line, oldest first."""
    try:
        done = subprocess.run(  # noqa: S603, an argv list, never a shell
            list(source.read),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError:
        raise _PassError(f"the read command {source.read[0]!r} was not found") from None
    except subprocess.TimeoutExpired:
        raise _PassError(f"the read command ran past {timeout:g} s") from None
    if done.returncode != 0:
        raise _PassError(f"the read command exited {done.returncode}")
    messages: list[dict[str, Any]] = []
    for number, line in enumerate(done.stdout.splitlines(), 1):
        if not line.strip():
            continue
        try:
            item = json.loads(line)
        except ValueError:
            raise _PassError(f"line {number} of the read command's output is not JSON") from None
        if not (
            isinstance(item, dict)
            and isinstance(item.get("id"), str)
            and item["id"]
            and isinstance(item.get("at"), str)
            and all(
                item.get(key) is None or isinstance(item[key], str) for key in ("from", "subject")
            )
        ):
            raise _PassError(
                f"line {number} of the read command's output is not a message: it needs a "
                "string id and at, and from and subject are strings when present"
            )
        messages.append(
            {
                "id": item["id"],
                "at": item["at"],
                "from": item.get("from"),
                "subject": item.get("subject"),
            }
        )
    return messages, {message["id"] for message in messages}


def _after(
    messages: Sequence[dict[str, Any]],
    last_id: str | None,
    last_at: str | None,
    last_ids: Iterable[str],
) -> list[dict[str, Any]]:
    """The messages after the cursor: after *last_id* while the source still holds it, else
    those later than *last_at* that were not among *last_ids*."""
    if last_id is None:
        return list(messages)
    for index, message in enumerate(messages):
        if message["id"] == last_id:
            return list(messages[index + 1 :])
    seen = set(last_ids)
    return [
        message
        for message in messages
        if message["id"] not in seen and (last_at is None or message["at"] > last_at)
    ]


# ── the store ───────────────────────────────────────────────────────────────────────────────


async def _has_table(db: Any, table: str) -> bool:
    if db.dialect == "sqlite":
        sql = "SELECT name FROM sqlite_master WHERE type = 'table' AND name = :table"
    else:
        sql = (
            "SELECT table_name AS name FROM information_schema.tables "
            "WHERE table_schema = current_schema() AND table_name = :table"
        )
    return await db.fetch_one(sql, {"table": table}) is not None


def _loads(value: Any, default: Any) -> Any:
    if value is None:
        return default
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return default


async def _watch_row(db: Any, session: str, key: str) -> dict[str, Any] | None:
    row = await db.fetch_one(
        f"SELECT * FROM {_WATCHES} WHERE session = :session AND source = :source",  # noqa: S608
        {"session": session, "source": key},
    )
    return dict(row) if row is not None else None


def _identity() -> tuple[int, float]:
    from lionhub.agent.interactive_sessions import _holder_identity

    pid, started = _holder_identity()
    if started is None:
        raise _refusal(
            "internal", "this process's start time cannot be read, so it cannot hold a watch"
        )
    return pid, float(started)


async def _claim(db: Any, session: str, key: str, me: tuple[int, float]) -> dict[str, Any]:
    """The watch row for *session* and *key*, held by this process: one watcher at a time."""
    from lionhub.agent.interactive_sessions import _integrity_error, _process_alive, _write

    pid, started = me
    now = time.time()
    row = await _watch_row(db, session, key)
    if row is None:
        try:
            await _write(
                db,
                f"INSERT INTO {_WATCHES} (session, source, holder_pid, holder_started, "  # noqa: S608
                "updated_at) VALUES (:session, :source, :pid, :started, :now)",
                {"session": session, "source": key, "pid": pid, "started": started, "now": now},
            )
        except _integrity_error():
            row = await _watch_row(db, session, key)
        else:
            return await _watch_row(db, session, key) or {}
    if row is None:
        raise _refusal("conflict", f"the watch on session {session!r} from {key} vanished.")
    holder, holder_started = row.get("holder_pid"), row.get("holder_started")
    if holder == pid and holder_started == started:
        return row
    if holder is not None and _process_alive(holder, holder_started) is not False:
        raise _refusal(
            "conflict",
            f"session {session!r} is already watched from {key} by pid {holder}; "
            "a session and source have one watcher.",
        )
    # Free, or held by a process that has gone: take it unless another watcher just did.
    params: dict[str, Any] = {"session": session, "source": key, "pid": pid}
    params.update(started=started, now=now, old_pid=holder, old_started=holder_started)
    held_by = "holder_pid IS NULL" if holder is None else "holder_pid = :old_pid"
    held_since = (
        "holder_started IS NULL" if holder_started is None else "holder_started = :old_started"
    )
    changed = await _write(
        db,
        f"UPDATE {_WATCHES} SET holder_pid = :pid, holder_started = :started, "  # noqa: S608
        f"updated_at = :now WHERE session = :session AND source = :source "
        f"AND {held_by} AND {held_since}",
        params,
    )
    if not changed:
        raise _refusal(
            "conflict", f"another watcher took session {session!r} from {key} at the same time."
        )
    return await _watch_row(db, session, key) or {}


async def _release(db: Any, session: str, key: str, me: tuple[int, float]) -> None:
    from lionhub.agent.interactive_sessions import _write

    await _write(
        db,
        f"UPDATE {_WATCHES} SET holder_pid = NULL, holder_started = NULL, "  # noqa: S608
        "updated_at = :now WHERE session = :session AND source = :source "
        "AND holder_pid = :pid AND holder_started = :started",
        {"session": session, "source": key, "pid": me[0], "started": me[1], "now": time.time()},
    )


async def _update(db: Any, session: str, key: str, **values: Any) -> None:
    from lionhub.agent.interactive_sessions import _write

    values["updated_at"] = time.time()
    assignments = ", ".join(f"{column} = :{column}" for column in values)
    await _write(
        db,
        f"UPDATE {_WATCHES} SET {assignments} "  # noqa: S608, fixed column names
        "WHERE session = :w_session AND source = :w_source",
        {**values, "w_session": session, "w_source": key},
    )


async def _beat(
    db: Any, session: str, key: str, result: str, delivered: int, now: float, **extra: Any
) -> None:
    """Record this pass's heartbeat, and anything else the pass settled with it."""
    await _update(
        db,
        session,
        key,
        heartbeat_at=now,
        heartbeat_result=result,
        heartbeat_delivered=delivered,
        **extra,
    )


# ── one pass ────────────────────────────────────────────────────────────────────────────────


def _fill(arg: str, session: Mapping[str, Any]) -> str:
    values = {
        "{session}": session.get("name"),
        "{tty}": session.get("terminal"),
        "{pid}": session.get("pid"),
        "{provider_session_id}": session.get("provider_session_id"),
    }
    for placeholder, value in values.items():
        arg = arg.replace(placeholder, "" if value is None else str(value))
    return arg


def _deliver(
    deliver: Sequence[str] | None,
    prompt: str,
    session: Mapping[str, Any],
    timeout: float,
    echo: Callable[[str], None],
) -> str | None:
    """Hand *prompt* to the delivery command on its stdin; why it failed, or None."""
    if not deliver:
        echo(prompt)
        return None
    argv = [_fill(arg, session) for arg in deliver]
    try:
        done = subprocess.run(  # noqa: S603, an argv list, never a shell
            argv,
            input=prompt + "\n",
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError:
        return f"the delivery command {argv[0]!r} was not found"
    except subprocess.TimeoutExpired:
        return f"the delivery command ran past {timeout:g} s"
    if done.returncode != 0:
        said = clean_field(done.stderr) if done.stderr.strip() else ""
        return f"the delivery command exited {done.returncode}" + (f": {said}" if said else "")
    return None


def _result(
    result: str, *, delivered: Sequence[str] = (), repeat: bool = False, error: str | None = None
) -> dict[str, Any]:
    return {"result": result, "delivered": list(delivered), "repeat": repeat, "error": error}


async def _pass(
    db: Any,
    session: Mapping[str, Any],
    watch: Mapping[str, Any],
    source: WatchSource,
    *,
    deliver: Sequence[str] | None,
    template: str,
    min_interval: float,
    timeout: float,
    echo: Callable[[str], None],
) -> dict[str, Any]:
    name, key = session["name"], source.key
    now = time.time()
    if session.get("state") != "live":
        await _beat(db, name, key, "not_live", 0, now)
        return _result("not_live")
    try:
        if source.kind == "team":
            messages, unread = _team_messages(source)
        else:
            messages, unread = _command_messages(source, timeout)
    except _PassError as exc:
        await _beat(db, name, key, "failed", 0, now, last_error=str(exc))
        return _result("failed", error=str(exc))

    intent = _loads(watch.get("intent"), None)
    if intent:
        # A pass died after delivering this and before committing it: deliver it once more.
        pending = list(intent.get("messages") or [])
        tail = _after(
            messages, intent.get("last_id"), intent.get("last_at"), [m["id"] for m in pending]
        )
        batch = pending + [message for message in tail if message["id"] in unread]
        target = tail[-1] if tail else {"id": intent.get("last_id"), "at": intent.get("last_at")}
        repeat = True
    else:
        new = _after(
            messages, watch.get("last_id"), watch.get("last_at"), _loads(watch.get("last_ids"), [])
        )
        batch = [message for message in new if message["id"] in unread]
        repeat = False
        if not batch:
            settled: dict[str, Any] = {}
            if new:
                # Read by the session already: the cursor passes them without a wake.
                settled = {
                    "last_id": new[-1]["id"],
                    "last_at": new[-1]["at"],
                    "last_ids": json.dumps([m["id"] for m in new]),
                }
            await _beat(db, name, key, "idle", 0, now, **settled)
            return _result("idle")
        target = new[-1]

    last_wake = watch.get("last_wake_at")
    if min_interval > 0 and last_wake is not None and now - float(last_wake) < min_interval:
        await _beat(db, name, key, "deferred", 0, now)
        return _result("deferred")

    ids = [message["id"] for message in batch]
    plan = {"messages": batch, "last_id": target["id"], "last_at": target["at"]}
    await _update(db, name, key, intent=json.dumps(plan))
    error = _deliver(
        deliver, build_prompt(name, batch, template=template, repeat=repeat), session, timeout, echo
    )
    if error is not None:
        # A failed attempt counts as a wake for min_interval, so a broken delivery command
        # is retried no sooner than any other wake would be.
        await _beat(db, name, key, "failed", 0, now, last_error=error, last_wake_at=now)
        return _result("failed", error=error)
    await _beat(
        db,
        name,
        key,
        "delivered",
        len(batch),
        now,
        intent=None,
        last_id=target["id"],
        last_at=target["at"],
        last_ids=json.dumps(ids),
        last_wake_at=now,
        last_error=None,
    )
    return _result("delivered", delivered=ids, repeat=repeat)


async def watch_pass(
    name: str,
    source: WatchSource,
    *,
    deliver: Sequence[str] | None = None,
    template: str = DEFAULT_TEMPLATE,
    min_interval: float = 0.0,
    timeout: float = DELIVERY_TIMEOUT_SECONDS,
    store: Callable[[], Any] | None = None,
    hold: bool = False,
    echo: Callable[[str], None] = print,
) -> dict[str, Any]:
    """One pass of the watch on session *name* from *source*.

    Takes the watch for this process (refused while another live process holds it), reads
    the source, and when the session is live and something new is unread, delivers one wake
    through *deliver*, or *echo* without one. The result is ``delivered``, ``idle``,
    ``deferred`` (inside *min_interval* of the last wake), ``not_live`` or ``failed``; every
    one is recorded as the watch's heartbeat. With *hold* the watch stays taken after the
    pass, for a loop of passes; ``release_watch`` gives it up.
    """
    from lionhub.agent.interactive_sessions import (
        _store_factory,
        get_session,
        validate_session_name,
    )

    validate_session_name(name)
    validate_template(template)
    me = _identity()
    async with _store_factory(store)() as db:
        session = await get_session(db, name)
        watch = await _claim(db, name, source.key, me)
        try:
            return await _pass(
                db,
                session,
                watch,
                source,
                deliver=deliver,
                template=template,
                min_interval=min_interval,
                timeout=timeout,
                echo=echo,
            )
        finally:
            if not hold:
                await _release(db, name, source.key, me)


async def release_watch(
    name: str, source: WatchSource, *, store: Callable[[], Any] | None = None
) -> None:
    """Give up this process's hold on the watch, if it has one."""
    from lionhub.agent.interactive_sessions import _store_factory

    me = _identity()
    async with _store_factory(store)() as db:
        await _release(db, name, source.key, me)


async def watches_for(db: Any, names: Iterable[str]) -> dict[str, list[dict[str, Any]]]:
    """The last heartbeat of every watch on the named sessions, by session name."""
    wanted = set(names)
    if not wanted or not await _has_table(db, _WATCHES):
        return {}
    rows = await db.fetch_all(
        f"SELECT session, source, heartbeat_at, heartbeat_result, heartbeat_delivered, "  # noqa: S608
        f"last_error FROM {_WATCHES} ORDER BY session, source"
    )
    found: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        if row["session"] not in wanted:
            continue
        found.setdefault(row["session"], []).append(
            {
                "source": row["source"],
                "at": row["heartbeat_at"],
                "result": row["heartbeat_result"],
                "delivered": row["heartbeat_delivered"],
                "last_error": row["last_error"],
            }
        )
    return found


# ── the loop note ───────────────────────────────────────────────────────────────────────────


async def _note_version(db: Any, name: str) -> int:
    if not await _has_table(db, _NOTES):
        return 0
    row = await db.fetch_one(
        f"SELECT MAX(version) AS version FROM {_NOTES} WHERE session = :session",  # noqa: S608
        {"session": name},
    )
    return int(row["version"] or 0) if row is not None else 0


async def read_note(db: Any, name: str) -> dict[str, Any]:
    """The newest version of session *name*'s note: its text, version and when it was written."""
    from lionhub.agent.interactive_sessions import get_session

    await get_session(db, name)
    row = None
    if await _has_table(db, _NOTES):
        row = await db.fetch_one(
            f"SELECT session, version, text, written_at FROM {_NOTES} "  # noqa: S608
            "WHERE session = :session ORDER BY version DESC LIMIT 1",
            {"session": name},
        )
    if row is None:
        raise _refusal("not_found", f"session {name!r} has no note.")
    return dict(row)


async def write_note(
    db: Any, name: str, text: str, *, expected_version: int | None = None
) -> dict[str, Any]:
    """Replace session *name*'s note with *text* as its next version.

    With *expected_version* the write is refused unless the note is at that version (0 for
    none yet). Two writers that read the same version cannot both write the next one: the
    second is refused, whether or not it named a version.
    """
    from lionhub.agent.interactive_sessions import _integrity_error, _write, get_session

    await get_session(db, name)
    current = await _note_version(db, name)
    if expected_version is not None and expected_version != current:
        raise _refusal(
            "conflict",
            f"the note of {name!r} is at version {current}, not {expected_version}; "
            "read it again before replacing it.",
        )
    now = time.time()
    try:
        await _write(
            db,
            f"INSERT INTO {_NOTES} (session, version, text, written_at) "  # noqa: S608
            "VALUES (:session, :version, :text, :now)",
            {"session": name, "version": current + 1, "text": text, "now": now},
        )
    except _integrity_error():
        raise _refusal(
            "conflict",
            f"another writer replaced the note of {name!r} first (version {current + 1}); "
            "read it again before replacing it.",
        ) from None
    return {"session": name, "version": current + 1, "written_at": now}
