"""Claude Code as a backend (lionagi ADR-0157 D6), restored from lion1's (lion1 ADR-0009).

`ClaudeCode` is the chat-completion shape: one `claude -p` per turn, `--max-turns 1`, so the only way
the model acts is LNDL in its text and every command goes through the runtime's handlers.

`ClaudeCodeSession` is that shape on one resumed CLI session: each turn sends only what the view
gained since the last, so the provider's prompt cache can hit on the unchanged prefix. Built with an
`actor`, it acts: each call opens a `ToolServer` for the run and turn it serves and hands the program
that server's MCP configuration, so the model calls the actor's handlers inside the call, and each
call lands on the run's record through `Actor.call`, checked as any command is.

Both start the program with its built-in tools off (`--tools ''`), `--setting-sources ''`,
`--strict-mcp-config` and `--disable-slash-commands`, so the turn's server is the only tool channel it
has and none of its skills is offered (ADR-0157 Amendment 10). Without the second the
CLI loads every CLAUDE.md and settings file it can find, measured at 34k cached input tokens per call
against 3.9k without. Without the third the account's claude.ai-connected MCP servers stay in the
request even under `--tools ''`, and a model given any tool can emit a tool call (measured: Sonnet
invented a `grep` tool it was never given). The program's pre-tool hook is not used: with its
built-in tools off, every tool call reaches the turn's server and is checked where the handler runs.
The flags leave four things on, which `_SWITCHES` turns off in the child's environment: the advisor, a
second model the first may hand the whole conversation to, and tool search, which holds tools back from
the request until the model searches for them (ADR-0157 Amendment 5); the reading of a file a prompt
names after an `@`, and the word that raises the effort of the prompt it stands in (Amendment 10).

A conversation is text for the model, and none of it is a command to the program. Under every flag here
the program still takes a prompt whose first character is a slash for a command of its own and answers it
with no call to the model (measured on 2.1.358), so such a prompt goes as a transcript, which begins with
the role of its first entry, in a new session and a resumed one (`_plain`, ADR-0157 Amendment 10).

The system prompt goes in a file only this user can read, gone when the call ends: a command line is
shown to every user of the machine, and is limited in length (ADR-0157 Amendment 10).

Before any prompt goes out a backend reads the program's release. One `MEASURED` names goes on. Any
other is checked first (ADR-0157 Amendment 9): the program is asked for one short answer, started as an
acting call starts it with one tool of the turn's server to offer, and told to write down each request
it sends. It is refused unless that tool, and no other, stands in those requests, and unless the check's
own prompt, which begins with a command and names a file, stands there whole and the file's text does
not (Amendment 10), and, in a directory of the backend's own, unless no email address stands there and the
program wrote no account into that directory (Amendment 12). The answer costs one small call on the login the backend runs on, which lands on `calls` marked `release_check`; what it
found is kept a day for every process of this user (`_kept`). The record is the program's own word on
what it sent: the check finds a release that came to offer more, never one built to deceive, against
which only a sandbox holds.

The backend reads the file the program's path names with every link followed, starts that file and no
other, and reads the release again whenever the path comes to name another file or the file there is
replaced (an updater repoints the link), so no call starts a release that was not read, short of a
file replaced between that look at its identity and the start: a window the check does not close.

The child's environment is the one the backend is given, and with none a short list of this
process's (`_ENV_KEPT`: its home, user, path, shell, temporary directory, locale and time zone): a
provider key in this process would otherwise be used ahead of the program's own login, and the
parent's other variables would reach the program (ADR-0157 D6, ADR-0142). `_SWITCHES` is set over either.

The program puts the email address of the account its configuration directory names in every request it
sends, and has no switch against it (measured on 2.1.358). Given a login's token in its environment it
needs nothing of that directory, so a backend given one, and no directory by name, starts it in an empty
one of its own, which goes with the backend (`_Config`, ADR-0157 Amendment 12).

A call that asks its program to start and fails lands on `calls` as a failed envelope before the
error is raised: the CLI's own result envelope when it printed one (a refused turn carries its cost),
else one whose cost is unknown, whatever failed (the start itself, output that is not text or holds
no result object, a figure that is not a number). A call refused before its program is asked to start
(a release refused, a run the actor does not hold, tools that cannot be offered, a server that cannot
open) leaves nothing of its own on `calls` and its session as it was. The error carries the CLI's whole
detail; the copy on `calls` keeps its head and tail within `_DIAGNOSTIC_CHARS` characters, counting what it left out. A session whose call failed or was
cancelled starts over from the view at its next call, and never goes on in a thread that call
touched.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import re
import shutil
import stat
import tempfile
import time
import uuid
import weakref
from collections import Counter
from collections.abc import Iterable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path

from pydantic import BaseModel

from lionagi.backends import _kept
from lionagi.backends.mcp_server import ToolServer, ToolServerError
from lionagi.runtime import _child
from lionagi.runtime.actor import Actor, Message, Profile, Reply, Run, RunRequest, SessionPlan
from lionagi.version import __version__

__all__ = ("MEASURED", "ClaudeCode", "ClaudeCodeError", "ClaudeCodeSession")

_logger = logging.getLogger(__name__)

# the program's releases whose tools were measured through this backend as built: the model offered
# only the turn's server tools, called by name with no tool search between. Every other release is
# checked by its own record of one request before any prompt (`_offers`, ADR-0157 Amendment 9).
# None stands here: 2.1.353 was measured by use (2026-12-22, `scripts/measure_cli_release.py`,
# ADR-0157 Amendments 4 and 7) with other fixed flags than `_FIXED` now holds (Amendment 10)
MEASURED: tuple[str, ...] = ()


class ClaudeCodeError(RuntimeError):
    def __init__(self, message: str, envelope: dict | None = None) -> None:
        super().__init__(message)
        self.envelope = (
            envelope  # the CLI's result envelope, minus the text, when a failed call printed one
        )


@dataclass
class _Release:
    """The program's release as a backend accepted it: the file it was read from and that file's
    identity then (`_identity`), the model and environment it was accepted for, and until when. Each call
    resolves the program's path again, reads the release again when any of these differs, and is handed
    the file read, which it starts in place of the path."""

    seen: tuple | None = None
    until: float = 0.0  # by `time.time`

    async def check(
        self, cli: str, env: dict[str, str] | None, model: str | None, calls: list[dict]
    ) -> str:
        found = _identity(cli)
        seen = (found, model, _child_env(env))
        if seen != self.seen or time.time() >= self.until:
            self.until = await _accepted(found, env, model, calls)
            self.seen = seen
        return found[0]


@dataclass
class ClaudeCode:
    """One `claude -p` per turn on the whole view, keeping no session."""

    model: str | None = None  # None: the CLI's default
    cli: str | None = None
    timeout: float = 300.0
    # the child's whole environment: the host's to set to its own login and nothing else (ADR-0142).
    # None: `_ENV_KEPT` of this process's, which holds no credential
    env: dict[str, str] | None = None
    calls: list[dict] = field(
        default_factory=list
    )  # the CLI's result envelope per call, minus the text
    # the CLI's --effort (low, medium, high, xhigh, max); None = its default
    effort: str | None = field(default=None, kw_only=True)
    # for the session a run that acts is given (`ClaudeCodeSession`): this shape opens none
    keep_sessions: bool = field(default=False, kw_only=True)
    _release: _Release = field(default_factory=_Release, repr=False)
    # not handed to a copy: a run's backend is a copy of its model's, and has a directory of its own
    _config: _Config = field(default_factory=lambda: _Config(), init=False, repr=False)

    def __post_init__(self) -> None:
        self.cli = self.cli or shutil.which("claude")
        if not self.cli:
            raise ClaudeCodeError("claude CLI not found on PATH")

    async def __call__(self, messages: list[Message]) -> Reply:
        _refuse_images(messages, ClaudeCodeError)
        env = self._config.env(self.env)
        program = await self._release.check(self.cli, self.env, self.model, self.calls)
        system = messages[0].content if messages and messages[0].role == "system" else ""
        prompt = _transcript(messages[1:] if system else messages)
        args = ["--max-turns", "1"]
        if self.effort:
            args += ["--effort", self.effort]
        try:
            text, envelope = await _exec(
                program,
                args,
                prompt,
                model=self.model,
                timeout=self.timeout,
                env=env,
                system=system,
            )
        except ClaudeCodeError as e:
            failed = {**(e.envelope or {"total_cost_usd": None}), "error": _clipped(str(e))}
            self.calls.append(failed)
            raise
        except asyncio.CancelledError:
            self.calls.append({"total_cost_usd": None, "error": _CANCELLED})
            raise
        self.calls.append(envelope)
        return Reply(
            text, prompt_tokens=_prompt_tokens(envelope), cost=envelope.get("total_cost_usd")
        )


@dataclass
class _Point:
    """A point a session can be resumed from: what one call left. Each call forks the session it
    resumes, so every earlier point stays on disk as it was and resumable."""

    id: str
    # (entry name, hash, characters) of each message it holds, in order; a reply is (_REPLY, hash, chars)
    content: tuple[tuple[str | None, int, int], ...]
    chars: int  # the characters it holds: every prompt sent and every reply
    prompt: int  # the characters its call's prompt stood in
    count: int | None  # that prompt's count, as the CLI reported it
    envelope: dict  # the call's envelope: the CLI's running totals follow the fork chain
    read: float  # when the provider last read or wrote its prefix: that call's first request, else its reply


class _Config:
    """The configuration directory of a backend that is given a token and no directory: empty, this user's
    alone, made for its first call, and gone once nothing holds this object any more or the interpreter
    exits."""

    def __init__(self) -> None:
        self._path: str | None = None

    def env(self, env: dict[str, str] | None, *, stays: bool = False) -> dict[str, str] | None:
        """The environment to start the program with: `env`, and this directory where it is to have one.
        Each call asks before it starts anything, since the caller can change `env` in between and the
        program can write here. Refused are a token that is given and empty (the program would go on with
        the machine's own login, whose address it sends, where the caller asked for the token's), a session
        whose files are to stay (`stays`) in a directory that goes, and a directory the program wrote an
        account into, which its next start would send."""
        if env is not None and env.get(_LOGIN) == "" and not env.get(_CONFIG_DIR):
            raise ClaudeCodeError(
                f"{_LOGIN} is empty in env, and Claude Code would use the machine's own login: "
                "give the token, or leave the variable out to use that login"
            )
        if not _takes_own_config(env):
            return env
        if stays:
            raise ClaudeCodeError(
                "keep_sessions, or a session_id given, leaves files in Claude Code's configuration "
                f"directory, and with {_LOGIN} that is one of the backend's own, which goes with it: "
                f"name the directory to keep them in as {_CONFIG_DIR} in env"
            )
        if self._path is not None and _names_account(Path(self._path)):
            raise ClaudeCodeError(
                "Claude Code wrote its account, or what cannot be read, into the backend's own "
                "configuration directory, and would send the account's email address from its next start "
                "on: go on with a new backend"
            )
        if self._path is None:
            try:
                self._path = tempfile.mkdtemp(prefix="lionagi-claude-")  # 0o700
            except OSError as e:
                raise ClaudeCodeError(
                    f"Claude Code's configuration directory could not be made: {e}"
                ) from None
            weakref.finalize(self, _remove_config, self._path, os.getpid())
        return {**(env or {}), _CONFIG_DIR: self._path}


class _Sessions:
    """The sessions a backend opened under ids it made itself, and where the program keeps their files.
    One that is dropped loses its file, and so do the rest once nothing holds this object any more or the
    interpreter exits. An id a caller handed in is none of them, so its file is never removed."""

    def __init__(self) -> None:
        # by id; None while no program was started with it, and for one whose file is to stay
        self._own: dict[str, Path | None] = {}
        weakref.finalize(self, _remove_sessions, self._own, os.getpid())

    def new(self) -> str:
        made = str(uuid.uuid4())
        self._own[made] = None
        return made

    def __contains__(self, session: str) -> bool:
        return session in self._own

    def opened(self, session: str, projects: Path | None) -> None:
        if session in self._own:
            self._own[session] = projects

    def drop(self, sessions: Iterable[str]) -> None:
        for session in sessions:
            if (projects := self._own.pop(session, None)) is not None:
                _remove_session(session, projects)


@dataclass
class _Step:
    """What a call does: open the session, go on from the current point, go on from an earlier point
    (`fork`), or start over from the whole view (`full`); with what it sends and what it expects."""

    kind: str
    base: _Point | None
    sends: list[Message]
    prompt: str
    frees: int  # characters starting over takes off every later prompt (negative: it adds them)
    tokens: int | None


@dataclass
class ClaudeCodeSession:
    """The chat-completion shape on one resumed CLI session: each turn sends only what the view
    gained since the last turn, and the CLI keeps the conversation, so the provider's prompt cache
    can hit on the unchanged prefix. The model's view is then the CLI's history, tool turns included.

    Without an actor, each call forks the session it resumes (`--fork-session`), so every call leaves
    a point the session can go on from. When the view changes under what the session holds (a
    context.hide, context.show or context.summarize, or the runtime's own fold event), the session
    either keeps what it holds, or starts over from a point the change left intact (one past the
    cache's hour priced as written again), sending the changed rest as one transcript, or from the
    whole view. It starts over only when that pays: what it frees, read on each of the next
    `payback` turns, must cost at least what it writes again (a cache write costs 20 reads, 40 on
    Opus 5.5 and 80 on Fable 5.1, by the model the CLI reports serving). The fold event always starts
    it over, and with it the CLI's tool-turn history goes (the fold is what bounds a chair's context;
    before it, one call read 14.8M tokens over its tool turns).

    A session built with an actor acts: it goes on in place, keeping no earlier point, and starts
    over from the whole view on a context directive's result or the fold event, unpriced, since this
    backend does not estimate the tool turns its CLI holds. A reopened entry the session lacks is sent
    as new, or read back from a point that still holds it when that is cheaper.

    A call that fails or is cancelled leaves its session to start over from the whole view at the
    run's next call: no point it passed is gone on from (ADR-0157 D6, lion1 ADR-0009 C4 and C7).

    The program keeps every session it runs in its own configuration directory under the child's
    home: each prompt and reply, one file per session and so one per fork. This backend removes the file
    of a session it opened once it can no longer go on from it: when the point is dropped, and otherwise
    when the backend is let go or the interpreter exits. `keep_sessions` leaves them all, and the session
    of an id a caller gave as `session_id` always stays (ADR-0157 Amendment 11). Neither has a place in a
    configuration directory of the backend's own, so with a token both ask for one by name."""

    model: str | None = None
    cli: str | None = None
    timeout: float = 300.0
    # with `actor` the session acts: the handlers the actor's profile offers the run it serves are its
    # tools, through a `ToolServer` opened for each call's run and turn, which the program names
    # mcp__<server>__<tool>; the model runs them inside the call, up to `max_turns` model turns (0: no
    # cap). Without, the chat shape: the model answers in text and the runtime runs its commands
    actor: Actor | None = None
    server: str = "lionagi"
    # None: 1 for the chat shape, no cap for one that acts. An acting session refuses 1: a model turn
    # that calls a tool ends before its result, so a call held to one turn could act and never answer.
    # With no cap, an acting call is bounded by `timeout` alone
    max_turns: int | None = None
    effort: str | None = (
        None  # the CLI's --effort (low, medium, high, xhigh, max); None = its default
    )
    cwd: str | Path | None = None
    # the child's whole environment: the host's to set to its own login and nothing else (ADR-0142).
    # None: `_ENV_KEPT` of this process's, which holds no credential
    env: dict[str, str] | None = None
    calls: list[dict] = field(default_factory=list)
    # the turns a restart the view asks for must repay itself in: the characters it frees, read on each
    # of them, against the characters it writes again at a cache write's price (_write_over_read reads)
    payback: int = 10
    # a prompt count and the characters it stood in, from a session before this backend's (a resumed
    # chat's last call): the first start's figure stands on it; each start after sets its own
    base: tuple[int, int] | None = None
    session_id: str = ""  # empty: one of the backend's own making
    sent: dict[str, int] = field(default_factory=dict)  # entry name -> hash of what the session got
    restarts: int = 0  # sessions started over because the view changed under them, or a call failed
    # leave the program's files of the sessions this backend opened, for whoever reads them after it
    keep_sessions: bool = field(default=False, kw_only=True)
    _last: dict | None = field(default=None, repr=False)
    _system: str | None = field(default=None, repr=False)
    _points: list[_Point] = field(default_factory=list, repr=False)  # the current session's last
    _failed: bool = field(default=False, repr=False)  # the current session's last call failed
    _run: str | None = field(default=None, repr=False)  # the record the current session serves
    _runs: dict[str, dict] = field(default_factory=dict, repr=False)  # the other records' sessions
    _release: _Release = field(default_factory=_Release, repr=False)
    _sessions: _Sessions = field(default_factory=_Sessions, repr=False)
    _config: _Config = field(default_factory=_Config, repr=False)  # where those sessions' files are
    _given: bool = field(default=False, repr=False)  # a caller gave a session's id

    def __post_init__(self) -> None:
        if self.session_id and self.session_id not in self._sessions:
            self._given = True
        self.session_id = self.session_id or self._sessions.new()
        if self.max_turns is None:
            self.max_turns = 0 if self.actor is not None else 1
        if self.actor is not None and self.max_turns == 1:
            raise ClaudeCodeError(
                "an acting session needs more than one model turn: the turn that calls a tool ends "
                "before the tool's result, so a call held to one turn could act and never answer"
            )
        self.cli = self.cli or shutil.which("claude")
        if not self.cli:
            raise ClaudeCodeError("claude CLI not found on PATH")

    async def __call__(self, messages: list[Message]) -> Reply:
        _refuse_images(messages, ClaudeCodeError)
        env = self._config.env(self.env, stays=self.keep_sessions or self._given)
        program = await self._release.check(self.cli, self.env, self.model, self.calls)
        system = messages[0].content if messages and messages[0].role == "system" else ""
        body = messages[1:] if system else messages
        run = messages[0].run if messages else None
        server: ToolServer | None = None
        if self.actor is not None:
            # the turn's tools are made before anything is sent: a run the actor does not hold live, or
            # handlers that cannot be offered, end the call with nothing gone out and nothing changed
            live = self.actor.runs.get(run) if run is not None else None
            if live is None:
                raise ClaudeCodeError(
                    f"{self.actor.name} has no live run {run!r} for the session to act in"
                )
            try:
                server = ToolServer(self.actor, run, live.turn, name=self.server)
            except ToolServerError as e:
                raise ClaudeCodeError(f"the turn's tools cannot be offered: {e}") from None
        if run is not None:
            # one session per record: the actor names the run on every message, and this backend
            # keeps a session per run id, so two runs through one backend never share a session
            self._switch(run)
        first = next((m for m in body if m.name is not None), None)
        if (
            run is None
            and self.sent
            and (
                system != self._system
                or (
                    first is not None
                    and first.name in self.sent
                    and self.sent[first.name] != hash(first.content)
                )
            )
        ):
            # a caller that names no run: entry names start over at _in0 in every run, so a first
            # entry already delivered with other content, or another system prompt, is a different
            # run on this backend. It gets its own session; nothing is treated as sent. The files of the
            # one before stay until the backend goes: a call of its may still be out
            self.session_id, self.sent, self._last, self._points = (
                self._sessions.new(),
                {},
                None,
                [],
            )
            self.base, self._failed = None, False
        self._system = system
        # decided on the view without its last entry when that entry is new (the notification the
        # actor wrote after asking `plan`), so the call does what the notification told
        held = {(n, h) for n, h, _ in self._points[-1].content} if self._points else set()
        tail: list[Message] = []
        if body and (body[-1].name, hash(body[-1].content)) not in held:
            body, tail = body[:-1], body[-1:]
        forced = any(
            m.spec == "fold" and (m.name, hash(m.content)) not in held for m in body + tail
        )
        step = self._step(body, tail, forced)
        args: list[str] = []
        if self.max_turns > 0:
            args += ["--max-turns", str(self.max_turns)]
        if self.effort:
            args += ["--effort", self.effort]
        if server is not None:
            args += ["--allowedTools", f"mcp__{self.server}"]
        sid = self.session_id if step.kind == "start" else self._sessions.new()
        if step.base is None:
            args += ["--session-id", sid]
        elif (
            server is not None
        ):  # an acting session goes on in place: its points past the latest are not kept
            sid = step.base.id
            args += ["--resume", sid]
        else:  # a fork: the point resumed stays as it was, and the call's session is a new one
            args += ["--resume", step.base.id, "--fork-session", "--session-id", sid]
        prompt = step.prompt
        # this run's own state, bound before the await: another run's call can switch the backend
        # to its session while this one is out, and what comes back belongs to this run
        points = self._points
        prev = step.base.envelope if step.base is not None else None
        if server is not None:
            try:
                await server.start()
            except (OSError, ToolServerError) as e:
                raise ClaudeCodeError(
                    f"the turn's tool server could not open: {type(e).__name__}: {e}"
                ) from None
            args += ["--mcp-config", str(server.config)]
        if step.kind in ("fork", "full"):
            self.restarts += 1
        self._sessions.opened(sid, None if self.keep_sessions else _projects(env, self.cwd))
        failed: ClaudeCodeError | None = None
        started = _clock()
        try:
            try:
                text, envelope = await _exec(
                    program,
                    args,
                    prompt,
                    model=self.model,
                    timeout=self.timeout,
                    cwd=self.cwd,
                    env=env,
                    persist=True,
                    # a session resumed keeps the one it was started with
                    system=system if step.base is None else "",
                )
            finally:
                if server is not None:
                    await server.close()
            if server is not None and server.refused:
                # a connection other than the program's own reached the turn's server, and may have
                # been there first: whatever the model answered, it may not have had its tools
                raise ClaudeCodeError(
                    f"the turn's tool server refused {len(server.refused)} connection(s) "
                    f"({'; '.join(server.refused)}): the program may not have reached its tools",
                    {k: v for k, v in envelope.items()},
                )
        except ClaudeCodeError as e:
            if e.envelope is None:
                self.calls.append({"total_cost_usd": None, "error": _clipped(str(e))})
                self._over(run, points, sid)
                raise
            failed, envelope = e, e.envelope
        except asyncio.CancelledError:
            self.calls.append({"total_cost_usd": None, "error": _CANCELLED})
            self._over(run, points, sid)
            raise
        # over a resumed session the CLI's cost and api time accumulate along the forks, its usage does
        # not: the share is read against the point resumed
        call = {
            **_delta(envelope, prev),
            "prompt_chars": (step.base.chars if step.base else 0) + len(prompt),
        }
        self.calls.append(call if failed is None else {**call, "error": _clipped(str(failed))})
        if failed is not None:
            self._over(run, points, sid)
            raise failed
        now = _clock()
        # the provider's hour runs from a request's read of the cache. The CLI times its turn from after
        # it started (which can wait on MCP servers) and prints when in that turn its first request went
        # out; both are this call's own (2.1.287), no running total. The reply's time less the rest of
        # the turn is that request, late by what the CLI takes from printing its answer to exiting (0.34
        # to 0.38 s measured with no MCP server, longer while servers shut down): the startup does not
        # age an entry, and the exit can leave one reading that much warmer than it is. A call making
        # several requests (an acting session's tool turns) is stamped at its first, which an acting
        # session never prices by. With either time missing or not a number, a first request after the
        # turn's end, or a turn longer than the call, the hour runs from the reply, so timing this backend
        # does not know never makes an entry the provider still holds read as expired
        turn_ms, first_ms = envelope.get("duration_ms"), envelope.get("time_to_request_ms")
        read_at = now
        if (
            all(isinstance(t, int | float) and not isinstance(t, bool) for t in (turn_ms, first_ms))
            and 0 <= first_ms <= turn_ms
            and turn_ms / 1000 <= now - started
        ):
            read_at = now - (turn_ms - first_ms) / 1000
        count = _prompt_tokens(envelope)
        if step.base is not None:
            # its prefix was read again: the provider keeps that entry longer. A request refreshes the
            # entry it hits, never the shorter prefixes inside it, so an earlier point's hour runs on
            step.base.read = read_at
        base = step.base
        content = (base.content if base else ()) + tuple(
            (m.name, hash(m.content), len(m.content)) for m in step.sends
        )
        content += ((_REPLY, hash(text), len(text)),)
        chars = (base.chars if base else 0) + len(prompt)
        point = _Point(
            str(envelope.get("session_id") or sid),
            content,
            chars + len(text),
            chars,
            count,
            envelope,
            read_at,
        )
        # past the cache's life a point costs its whole prefix again, as starting over does: it goes
        before = {p.id for p in points} | {sid}
        points[:] = [p for p in points if now - p.read < _CACHE_TTL_S and server is None] + [point]
        self._sessions.drop(before - {p.id for p in points})
        state: dict = {
            "session_id": point.id,
            "sent": _named(content),
            "_last": envelope,
            "_failed": False,
        }
        if step.kind in ("start", "full") and count is not None:
            state["base"] = (count, chars)
        self._keep(run, state)
        return Reply(text, prompt_tokens=count, cost=call.get("total_cost_usd"))

    def plan(
        self, view: list[Message], *, forced: bool = False, run: str | None = None
    ) -> SessionPlan:
        """What the next call on this view does, asked before the notification is written: whether
        the session starts over, what it holds beyond the view, and the count it will stand in
        (lion1 ADR-0009/C4). The call decides the same on the same view, unless a point's cache hour
        ends between the two (S13). `run` names the record even when its view is still empty (a run
        with no inputs, before its first call), so another run's session is never the one planned."""
        run = run if run is not None else view[0].run if view else None
        if run is not None:
            self._switch(run)
        step = self._step(list(view), [], forced)
        # an acting session also holds its CLI's tool turns, which this backend does not estimate: no
        # figure beats a low one
        beyond = (
            _beyond(view, self._points[-1].content) if self._points and self.actor is None else 0
        )
        return SessionPlan(step.kind in ("fork", "full"), max(0, beyond) // 4, step.tokens)

    def _step(self, view: list[Message], tail: list[Message], forced: bool) -> _Step:
        """The call's step. `view` decides; `tail`, new either way, rides whatever is sent."""
        if not self._points:
            prompt = _prompt(view + tail)
            tokens = None
            if self.base is not None:
                tokens = self.base[0] + (len(_prompt(view)) - self.base[1]) // 4
            # a session whose last call failed starts over: told as a restart, never gone on from
            return _Step("full" if self._failed else "start", None, view + tail, prompt, 0, tokens)
        cur = self._points[-1]
        new = _new(view, cur.content)
        sends = new + [m for m in _new(tail, cur.content) if m not in new] or (view + tail)[-1:]
        cont = _Step("continue", cur, sends, _plain(sends), 0, None)
        kept = cur.chars + len(_plain(new))  # what the session holds going on, the tail aside
        if cur.count is not None:
            cont.tokens = cur.count + (kept - cur.prompt) // 4
        if self.actor is not None:
            # an acting session's CLI holds its own tool turns, which starting over is there to drop and
            # this backend does not estimate, so no price can be set: a context directive's result or
            # the fold starts it over whole, and it goes on through any other change
            if not forced and not any(m.spec in _CONTEXT for m in new + tail):
                return cont
        elif not forced and _prefix(cur.content, view) is not None:
            return cont
        whole = len(_prompt(view))
        tokens = None if self.base is None else self.base[0] + (whole - self.base[1]) // 4
        full = _Step("full", None, view + tail, _prompt(view + tail), kept - whole, tokens)
        if self.actor is not None:
            return full
        # the view changed under the session: each way of starting over, priced against going on. The
        # characters written beyond going on's: a point past the cache's life is written again whole,
        # system prompt and all, and so is the current one, which going on would then write too
        options: list[tuple[int, _Step]] = []
        now = _clock()
        system = len(self._system or "")  # a new session writes it again; a warm point holds it
        stale = system + cur.chars if now - cur.read >= _CACHE_TTL_S else 0
        for p in reversed(self._points):
            k = _prefix(p.content, view)
            if k is None:
                continue
            rest = _prompt(view[k:])
            size = p.chars + len(rest)
            cold = system + p.chars if now - p.read >= _CACHE_TTL_S else 0
            writes = len(rest) - len(_plain(new)) - stale + cold
            tokens = None if p.count is None else p.count + (size - p.prompt) // 4
            step = _Step("fork", p, view[k:] + tail, _prompt(view[k:] + tail), kept - size, tokens)
            options.append((writes, step))
        options.append((system + whole - len(_plain(new)) - stale, full))
        ratio = _write_over_read(cur.envelope, self.model, self.env)
        writes, best = min(options, key=lambda o: ratio * o[0] - self.payback * o[1].frees)
        if forced or (best.frees > 0 and self.payback * best.frees >= ratio * writes):
            return best
        return cont

    def _over(self, run: str | None, points: list[_Point], sid: str) -> None:
        """The session a failed or cancelled call served starts over at the run's next call, from the
        whole view, in a session of its own: no point it passed, nor `sid`, the session the call ran in,
        is gone on from."""
        gone = {p.id for p in points} | {sid}
        points.clear()
        self._keep(
            run, {"session_id": self._sessions.new(), "sent": {}, "_last": None, "_failed": True}
        )
        self._sessions.drop(gone)

    def _keep(self, run: str | None, state: dict) -> None:
        """A call's outcome on its own run's session: the current one, or the one parked by another
        run's switch while the call was out."""
        for key, value in state.items():
            if run is None or run == self._run:
                setattr(self, key, value)
            else:
                self._runs[run][key] = value

    def _switch(self, run: str) -> None:
        """Make `run`'s session the current one, parking the session of the run served before."""
        if run == self._run:
            return
        keys = ("session_id", "sent", "_last", "_system", "_points", "base", "_failed")
        if self._run is not None:
            self._runs[self._run] = {k: getattr(self, k) for k in keys}
        saved = self._runs.pop(run, None)
        if saved is not None:
            for k in keys:
                setattr(self, k, saved[k])
        elif self._run is not None or self.sent:
            self.session_id, self.sent = self._sessions.new(), {}
            self._last, self._system = None, None
            self._points, self.base, self._failed = [], None, False
        self._run = run


async def _accepted(
    found: tuple[str, tuple[int, ...]],
    env: dict[str, str] | None,
    model: str | None,
    calls: list[dict],
) -> float:
    """Until when the program may be started, by `time.time`: for good on a release `MEASURED` names,
    else for what a check of it leaves (`_kept.once`). A release that is refused, or that cannot be read
    or checked, is an error. The release is read by running the program as a call would run it: this says
    how a release keeps its tools, never whether the program the caller named is to be trusted."""
    program, identity = found
    code, out = await _version(program, env)
    match = re.search(r"\d+\.\d+\.\d+\S*", out) if code == 0 else None
    if match is None:
        raise ClaudeCodeError(
            f"a CLI that printed no release ({_clipped(out)!r}) is not started: {program}"
        )
    release = match.group()
    if release in MEASURED:
        return math.inf
    # what the answer stands on: another program, model, login, environment or way of starting it is
    # checked on its own. The kept names say nothing of tools, but for the home, which holds the login
    child = _child_env(env)
    depends = {
        "program": [program, *identity],
        "release": release,
        "lionagi": __version__,
        "model": model,
        "args": [*_FIXED, "--system-prompt-file", _CHECK_SYSTEM, *_check_args("")],
        "switches": _SWITCHES,
        "prompt": _check_prompt(),
        "env": {k: v for k, v in child.items() if k == "HOME" or k not in _ENV_KEPT},
        "own config": _takes_own_config(env),
    }
    try:
        until, refused = await _kept.once(
            "claude-code",
            depends,
            lambda folder: _offers(folder, program, release, env, model, calls),
            wait=_CHECK_S + _RELEASE_S,
        )
    except (_kept.NotKeptError, OSError) as e:
        raise ClaudeCodeError(f"Claude Code {release} was not checked: {e}") from None
    if refused is not None:
        raise ClaudeCodeError(refused)
    return until


class _Listed(BaseModel):
    """Does nothing. Never call it."""

    __spec_name__ = "release_check"


def _check_args(config: str) -> list[str]:
    return [
        *("--allowedTools", f"mcp__{_CHECK_SERVER}"),
        *("--mcp-config", config),
    ]


def _check_prompt() -> str:
    """The check's prompt, in the form a conversation of these words is sent in."""
    return _plain([Message("user", f"/help @{_CHECK_FILE} is a line of text. Reply with OK.")])


async def _offers(
    folder: Path,
    program: str,
    release: str,
    env: dict[str, str] | None,
    model: str | None,
    calls: list[dict],
) -> str | None:
    """Why a release is refused, or None: whether the requests the program sends its model offer the
    turn's tool and nothing else, and hold the prompt as it was written and nothing of the file it names,
    read from the program's own record of them (`_records`). It is started in a directory that holds that
    file alone, with an acting call's arguments, switches and environment and a turn's server that offers
    one tool. Where a call has a configuration directory of the backend's own so has the check, and the
    account may then stand neither in a request nor in that directory. The record holds this account's data, so its directory, one in `folder`, is this
    user's alone and gone when this returns, and no error repeats more of it than a tool's name."""
    # one check runs at a time, so what stands there now a killed process left
    for left in folder.glob(f"{_CHECK_BOX}*"):
        _remove(left)
    actor = Actor(f"release-check-{uuid.uuid4().hex}")
    actor.handler(_Listed, effect="pure")(lambda req, ctx: "nothing was done")
    run = Run(
        actor, actor.check(Profile("check", specs=frozenset({"release_check"}))), RunRequest()
    )
    run.turn = 1
    actor.runs[run.id] = run
    mark = {"release_check": release}
    prompt, inside = _check_prompt(), uuid.uuid4().hex
    box = Path(tempfile.mkdtemp(prefix=_CHECK_BOX, dir=folder))  # 0o700: this user alone
    try:
        records, work = box / "requests", box / "work"
        records.mkdir()
        work.mkdir()
        (work / _CHECK_FILE).write_text(inside)
        child, config = _child_env(env), None
        if _takes_own_config(env):
            config = box / "config"
            config.mkdir()
            child[_CONFIG_DIR] = str(config)
        try:
            async with ToolServer(actor, run.id, run.turn, name=_CHECK_SERVER) as server:
                _, envelope = await _exec(
                    program,
                    _check_args(str(server.config)),
                    prompt,
                    model=model,
                    timeout=_CHECK_S,
                    cwd=work,
                    env={**child, **_records(records)},
                    system=_CHECK_SYSTEM,
                )
        except (ClaudeCodeError, OSError, ToolServerError) as e:
            spent = getattr(e, "envelope", None) or {"total_cost_usd": None}
            calls.append({**spent, "error": _clipped(str(e)), **mark})
            raise ClaudeCodeError(f"Claude Code {release} could not be checked: {e}") from None
        except asyncio.CancelledError:
            calls.append({"total_cost_usd": None, "error": _CANCELLED, **mark})
            raise
        calls.append({**envelope, **mark})
        requests = _requests(records)
        named = config is not None and _names_account(config)
    finally:
        _remove(box)
    tool = f"mcp__{_CHECK_SERVER}__release_check"
    offered = set(_tool_names(requests))
    if not requests:
        why = "left no record of its requests that can be read, so what it offers is not known"
    elif more := sorted(offered - {tool}):
        why = f"offers its model tools the turn did not: {_clipped(', '.join(more))}"
    elif tool not in offered:
        why = "did not offer its model the turn's tool"
    elif not any(prompt in text for body in requests for text in _texts(body.get("messages"))):
        why = "did not send its model a prompt that names a command as it was written"
    elif any(inside in text for text in _texts(requests)):
        why = "sent its model the text of a file the prompt names"
    elif config is not None and any(_ADDRESS.search(text) for text in _texts(requests)):
        why = "sent its model an email address from a configuration directory that names no account"
    elif named:
        why = "wrote the account into a configuration directory of the backend's own"
    else:
        return None
    return f"Claude Code {release} is not started: checked with its own tools off, it {why}"


def _names_account(config: Path) -> bool:
    """Whether the program's own file in its configuration directory names an account, which it would put
    in the requests of its next start. A file that cannot be read may name one."""
    try:
        written = json.loads((config / ".claude.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return False
    except (OSError, ValueError):
        return True
    return not isinstance(written, dict) or bool(written.get("oauthAccount"))


def _records(directory: Path) -> dict[str, str]:
    """What has the program write each request it sends to a file in `directory`, whole. That is a part of
    its telemetry, which goes nowhere: to a port of this machine nothing listens on, and not to a
    collector the caller's environment names, for the logs alone too."""
    return {
        "CLAUDE_CODE_ENABLE_TELEMETRY": "1",
        "OTEL_LOG_RAW_API_BODIES": f"file:{directory}",
        "OTEL_LOGS_EXPORTER": "otlp",
        "OTEL_METRICS_EXPORTER": "none",
        "OTEL_TRACES_EXPORTER": "none",
        "OTEL_EXPORTER_OTLP_PROTOCOL": "http/json",
        "OTEL_EXPORTER_OTLP_LOGS_PROTOCOL": "http/json",
        "OTEL_EXPORTER_OTLP_ENDPOINT": "http://127.0.0.1:9",
        "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT": "http://127.0.0.1:9/v1/logs",
    }


def _requests(directory: Path) -> list[dict]:
    """The body of every recorded request, or none at all when one of them cannot be read."""
    bodies: list[dict] = []
    for path in directory.rglob("*.request.json"):
        try:
            body = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        if not isinstance(body, dict):
            return []
        bodies.append(body)
    return bodies


def _texts(node: object) -> Iterator[str]:
    """Every text anywhere in a part of a request, its keys left out."""
    if isinstance(node, str):
        yield node
    elif isinstance(node, list | dict):
        for item in node.values() if isinstance(node, dict) else node:
            yield from _texts(item)


def _tool_names(node: object) -> Iterator[str]:
    """The name of every tool defined anywhere in a request, its type for one with no name, and an entry
    for each server the provider itself is to reach. A tool's own schema is not looked into."""
    if isinstance(node, list):
        for item in node:
            yield from _tool_names(item)
    elif isinstance(node, dict):
        for key, value in node.items():
            if key in ("tools", "mcp_servers"):
                for tool in value if isinstance(value, list) else [value]:
                    said = (
                        (tool.get("name") or tool.get("type")) if isinstance(tool, dict) else tool
                    )
                    yield str(said) if key == "tools" else f"the server {said}"
            elif key != "input":  # a call's arguments, whatever keys they hold
                yield from _tool_names(value)


def _remove(directory: Path) -> None:
    try:
        shutil.rmtree(directory)
    except OSError as e:
        raise ClaudeCodeError(
            f"the record of a check holds this account's data and could not be removed: {directory}: "
            f"{e.strerror}"
        ) from None


async def _version(cli: str, env: dict[str, str] | None) -> tuple[int | None, str]:
    """`claude --version` with nothing on its stdin, within `_RELEASE_S`: its exit code, None when it
    did not end in time, and what it printed. The child is stopped on a timeout or a cancel, as a
    call's is; one that cannot start printed nothing."""
    try:
        proc = await _child.start(cli, "--version", env=_child_env(env))
    except OSError as e:
        return None, f"it could not start: {e.strerror or e}"
    try:
        out, err = await proc.communicate(None, _RELEASE_S)
    except TimeoutError:
        return None, f"nothing within {_RELEASE_S}s"
    return proc.returncode, (out + err).decode(errors="replace")


def _write_over_read(envelope: dict, model: str | None, env: dict[str, str] | None = None) -> int:
    """A cache write's price in reads for the model the CLI reported serving the call (the one that
    took the most input when it names several), else for the model asked for, a family alias read as
    the model the CLI resolves it to. A served name that is no model id falls through to the one asked
    for; a model id the table does not name prices at 20, the table's usual, and so does nothing named.
    An alias resolves in `env`, the child's environment as `_child_env` gives it."""
    served = envelope.get("modelUsage")
    if isinstance(served, dict) and served:

        def taken(item: tuple[str, object]) -> int:
            entry = item[1] if isinstance(item[1], dict) else {}
            return sum(
                int(_number(entry.get(k)) or 0)
                for k in ("inputTokens", "cacheReadInputTokens", "cacheCreationInputTokens")
            )

        name, entry = max(served.items(), key=taken)
        for said in ((entry.get("canonicalModel") if isinstance(entry, dict) else None), name):
            if (ratio := _ratio(said, env)) is not None:
                return ratio
    ratio = _ratio(model, env)
    return 20 if ratio is None else ratio


def _ratio(model: object, env: dict[str, str] | None = None) -> int | None:
    """The table's price for a model id, a family alias resolved first in the child's environment;
    None for a name that is neither, which says nothing about the model."""
    if not isinstance(model, str):
        return None
    model = model.removesuffix("[1m]")  # the same model with the long context
    if model in _ALIASES:
        model = _child_env(env).get(f"ANTHROPIC_DEFAULT_{model.upper()}_MODEL") or _ALIASES[model]
    if not model.startswith("claude-"):
        return None
    # an entry names its model and an id continuing it after a hyphen (a dated id), never another id
    # that only begins alike
    return next(
        (
            r
            for name, r in _WRITE_OVER_READ.items()
            if model == name or model.startswith(f"{name}-")
        ),
        20,
    )


def _prompt_tokens(envelope: dict) -> int | None:
    """The last model turn's prompt: fresh input, cache read and cache write, the CLI's own context
    included. The envelope's `usage` sums the call's turns (what the call cost); the context the next
    turn stands in is the last turn's, which `usage.iterations` carries when the CLI printed it (one
    `message` entry, measured 2026-09-24: 31895 of a 188926 total over 6 turns), else the sum over
    `num_turns`, an average that reads low by up to half the call's own growth."""
    usage = envelope.get("usage")
    parts = ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
    if not isinstance(usage, dict) or not any(k in usage for k in parts):
        return None
    iterations = usage.get("iterations")
    if isinstance(iterations, list) and iterations and isinstance(iterations[-1], dict):
        last = iterations[-1]
        if any(k in last for k in parts):
            return sum(int(_number(last.get(k)) or 0) for k in parts)
    turns = max(1, int(_number(envelope.get("num_turns")) or 1))
    return sum(int(_number(usage.get(k)) or 0) for k in parts) // turns


def _delta(envelope: dict, prev: dict | None) -> dict:
    """What this call alone spent. Measured on a resumed session (three calls, 2026-09-20): `usage`
    is this call's own, while `total_cost_usd`, `duration_api_ms` and `modelUsage` accumulate over
    the session, so only those two are taken as deltas; the running totals stay under `cumulative`."""
    out = dict(envelope)
    out["cumulative"] = {
        "total_cost_usd": envelope.get("total_cost_usd"),
        "duration_api_ms": envelope.get("duration_api_ms"),
    }
    if prev is None:
        return out
    for k in ("total_cost_usd", "duration_api_ms"):
        # a running total missing on either side, or one below the last, leaves this call's share
        # unknown, never negative: a total that went down was not accumulated over the last one
        now, before = _number(envelope.get(k)), _number(prev.get(k))
        out[k] = None if now is None or before is None or now < before else now - before
    return out


def _projects(env: dict[str, str] | None, cwd: str | Path | None) -> Path | None:
    """Where a program started with this environment and directory keeps its sessions, one folder in it
    for each directory it is started in; None when the environment names no home."""
    child = _child_env(env)
    if own := child.get(_CONFIG_DIR):
        return Path(cwd or ".", own, "projects").absolute()
    if home := child.get("HOME"):
        return Path(cwd or ".", home, ".claude", "projects").absolute()
    return None


def _remove_session(session: str, projects: Path) -> None:
    """Remove the file the program keeps of `session`, `<id>.jsonl` in a folder of `projects`: a regular
    file of that very name and nothing else, and no folder. A folder that is a link is looked in as any
    other, since the program writes through it. A file that is not there is no error, and one that cannot
    be looked for or removed is a warning, since the call it belongs to stands."""
    name = f"{uuid.UUID(session)}.jsonl"
    try:
        with os.scandir(projects) as found:
            folders = [folder.path for folder in found]
    except (FileNotFoundError, NotADirectoryError):  # the program kept nothing there
        return
    except OSError as e:
        _logger.warning("the file of a Claude Code session may stay: %s", e)
        return
    met = False
    refused: OSError | None = None
    for folder in folders:
        path = os.path.join(folder, name)
        try:
            if not stat.S_ISREG(os.lstat(path).st_mode):
                continue
        except (FileNotFoundError, NotADirectoryError):  # not in this one, or this one is no folder
            continue
        except OSError as e:
            refused = e
            continue
        met = True
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass
        except OSError as e:
            _logger.warning("the file of a Claude Code session stays: %s", e)
    if refused is not None and not met:  # it may be in the folder that could not be looked in
        _logger.warning("the file of a Claude Code session may stay: %s", refused)


def _remove_sessions(own: dict[str, Path | None], pid: int) -> None:
    """Remove the files of every session in `own`, unless this process is a fork of `pid`, whose sessions
    they are."""
    if os.getpid() != pid:
        return
    for session, projects in own.items():
        if projects is not None:
            _remove_session(session, projects)


def _remove_config(path: str, pid: int) -> None:
    """Remove a backend's own configuration directory, unless this process is a fork of `pid`, whose it is."""
    if os.getpid() != pid:
        return
    try:
        shutil.rmtree(path)
    except FileNotFoundError:
        pass
    except OSError as e:
        _logger.warning("a configuration directory of Claude Code stays: %s", e)


@contextmanager
def _system_file(system: str) -> Iterator[str | None]:
    """The path of a file that holds the system prompt and that this user alone can read, gone when the
    call ends however it ends; None when there is no system prompt."""
    if not system:
        yield None
        return
    try:
        fd, path = tempfile.mkstemp(prefix="lionagi-system-", suffix=".txt")  # 0o600
    except OSError as e:
        raise ClaudeCodeError(f"the system prompt could not be written: {e}") from None
    try:
        try:
            with os.fdopen(fd, "wb") as file:
                file.write(system.encode())
        except (OSError, ValueError) as e:  # no room, or text that is not UTF-8
            raise ClaudeCodeError(f"the system prompt could not be written: {e}") from None
        yield path
    finally:
        with suppress(OSError):
            os.unlink(path)


async def _exec(
    cli: str,
    args: list[str],
    prompt: str,
    *,
    model: str | None,
    timeout: float,
    cwd: str | Path | None = None,
    env: dict[str, str] | None = None,
    persist: bool = False,
    system: str = "",
) -> tuple[str, dict]:
    argv = [cli, "-p", "--output-format", "json"]
    if not persist:
        argv.append("--no-session-persistence")
    if model:
        argv += ["--model", model]
    argv += args
    with _system_file(system) as path:
        if path is not None:
            argv += ["--system-prompt-file", path]
        # the program's own tools off, no settings or CLAUDE.md read, no MCP server but one the call
        # names, and no skill of the program's (ADR-0157 D6 and Amendment 10): in one place and
        # last, so no caller's arguments can leave any of them out or name them again after them
        argv += _FIXED
        try:
            proc = await _child.start(
                *argv,
                stdin=True,
                cwd=cwd or None,
                env={**_child_env(env), **_SWITCHES},  # last, as the flags are
            )
        except OSError as e:
            raise ClaudeCodeError(f"claude could not start: {type(e).__name__}: {e}") from None
        try:
            out, err = await proc.communicate(prompt.encode(), timeout)
        except TimeoutError:
            raise ClaudeCodeError(f"claude did not answer within {timeout}s") from None
    if proc.returncode != 0:
        # the CLI reports some failures as a JSON result on stdout with nothing on stderr: a turn the
        # model ended with stop_reason "refusal" and no text is one (seen on a code-review prompt);
        # that result carries what the call cost, so it rides on the error
        try:
            data = json.loads(out.decode(errors="replace"))
        except json.JSONDecodeError:
            data = None
        envelope = _envelope(data) if isinstance(data, dict) else None
        detail = err.decode(errors="replace").strip()
        if not detail:
            # the result's text is the reason when there is any: a usage limit is told there, under a
            # stop_reason that says nothing of it
            stop = envelope.get("stop_reason") if envelope else None
            said = data.get("result") if envelope else None
            said = said.strip() if isinstance(said, str) else ""
            detail = (
                f"stop_reason {stop}, {said or 'no text'}"
                if stop
                else out.decode(errors="replace").strip()
            )
        raise ClaudeCodeError(f"claude exited {proc.returncode}: {detail}", envelope)
    try:
        data = json.loads(out.decode())
    except ValueError as e:  # not UTF-8, or not JSON
        raise ClaudeCodeError(f"unparseable claude output: {e}: {out!r}") from None
    if not isinstance(data, dict):
        raise ClaudeCodeError(f"claude printed no result object: {out!r}")
    envelope = _envelope(data)
    if data.get("is_error"):
        raise ClaudeCodeError(
            f"claude reported {data.get('subtype')}: {data.get('result')}", envelope
        )
    text = data.get("result")
    if not isinstance(text, str):
        raise ClaudeCodeError(f"claude's result is no text: {text!r}", envelope)
    earlier = data.get("earlier_results", [])
    if not isinstance(earlier, list) or not all(isinstance(t, str) for t in earlier):
        raise ClaudeCodeError(f"claude's earlier results are no texts: {earlier!r}", envelope)
    return "\n\n".join(t for t in (*earlier, text) if t), envelope


def _envelope(data: dict) -> dict:
    """The CLI's result object minus the model's text. `result` is the text of the last turn. When work
    in the background started that turn, `earlier_results` holds what the turns before it answered,
    oldest first (from release 2.1.353 on)."""
    return {k: v for k, v in data.items() if k not in ("result", "earlier_results")}


def _child_env(env: dict[str, str] | None) -> dict[str, str]:
    """The child's whole environment: `env` as given, else `_ENV_KEPT` of this process's."""
    if env is not None:
        return dict(env)
    return {name: os.environ[name] for name in _ENV_KEPT if name in os.environ}


def _takes_own_config(env: dict[str, str] | None) -> bool:
    """Whether the program is started in a configuration directory of the backend's own: the environment
    given holds a login's token and names no directory."""
    return env is not None and bool(env.get(_LOGIN)) and not env.get(_CONFIG_DIR)


def _identity(cli: str) -> tuple[str, tuple[int, ...]]:
    """The file `cli` names with every link followed, and what tells it from a file put in its
    place: its device, inode, size and times. A program that is gone is refused."""
    path = os.path.realpath(cli)
    try:
        st = os.stat(path)
    except OSError as e:
        raise ClaudeCodeError(f"the program {cli} is gone ({path}): {e.strerror or e}") from None
    return path, (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def _number(value: object) -> int | float | None:
    """A figure the program printed, or None for anything that is no finite number."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return value if math.isfinite(value) else None


def _clipped(text: str) -> str:
    """A failed call's diagnostic text as `calls` keeps it: whole within `_DIAGNOSTIC_CHARS`, else
    its head and its tail (where a CLI's reason usually is) around a line counting the characters
    left out, the whole no longer than the cap. The error raised keeps all of it."""
    if len(text) <= _DIAGNOSTIC_CHARS:
        return text
    room = _DIAGNOSTIC_CHARS - len(
        f"\n[{len(text)} characters omitted]\n"
    )  # the mark at its longest
    head = room // 2
    return (
        text[:head]
        + f"\n[{len(text) - room} characters omitted]\n"
        + text[len(text) - room + head :]
    )


# a restart's price, a character written to the hour-long cache in reads of one, by model: a write is 2
# times the model's input price and a read 0.1 times, except 0.05 on Opus 5.5 and 0.025 on Fable 5.1 and
# Mythos 5.1 (Anthropic's published pricing table)
_WRITE_OVER_READ = {"claude-opus-5-5": 40, "claude-fable-5-1": 80, "claude-mythos-5-1": 80}
# what the CLI runs for a family alias unless ANTHROPIC_DEFAULT_<FAMILY>_MODEL names another (the
# model Claude Code 2.1.287 reported serving for each, 2026-10-02); `--setting-sources ''` keeps user
# and project settings from moving it
_ALIASES = {
    "opus": "claude-opus-5-5",
    "fable": "claude-fable-5-1",
    "sonnet": "claude-sonnet-5-5",
    "haiku": "claude-haiku-4-5",
}
_CONTEXT = frozenset({"context.hide", "context.show", "context.summarize"})
_CACHE_TTL_S = (
    3600.0  # the provider's cache life the CLI writes for (`ephemeral_1h`), from its last read
)
_DIAGNOSTIC_CHARS = (
    4096  # the most characters of a call's error, stream, stderr or note `calls` keeps
)
_RELEASE_S = 60.0  # how long the program has to print its release
_CHECK_S = 120.0  # how long it has to answer the check of a release
_CHECK_SERVER = "lionagi"
_CHECK_SYSTEM = "Answer with the one word asked for."
_CHECK_FILE = "release-check.txt"  # its prompt names this file, and no request may hold its text
_LOGIN = "CLAUDE_CODE_OAUTH_TOKEN"  # the variable that holds a login's token (`claude setup-token`)
_CONFIG_DIR = "CLAUDE_CONFIG_DIR"  # and the one that names the program's configuration directory
_ADDRESS = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_CHECK_BOX = "check-of-claude-code-"  # and a random end: nothing kept beside it begins so
# the flags of every call: the program's own tools off, no settings read, no MCP server but the turn's,
# no skill
_FIXED = (
    *("--tools", ""),
    *("--setting-sources", ""),
    "--strict-mcp-config",
    "--disable-slash-commands",
)
# set for every call over whatever environment the child is given: what the flags leave on, off. The last
# two would let words of a conversation have a file read into it or its effort raised
_SWITCHES = {
    "CLAUDE_CODE_DISABLE_ADVISOR_TOOL": "1",
    "ENABLE_TOOL_SEARCH": "false",
    "CLAUDE_CODE_DISABLE_ATTACHMENTS": "1",
    "CLAUDE_CODE_DISABLE_ULTRATHINK": "1",
}
# what a child is given of this process's environment when the backend is given none: its home, user,
# path, shell, temporary directory, locale and time zone, and no credential (ADR-0157 D6, ADR-0142)
_ENV_KEPT = (
    "HOME",
    "USER",
    "LOGNAME",
    "PATH",
    "SHELL",
    "TMPDIR",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TZ",
)
_CANCELLED = "the call was cancelled before it answered"
_clock = time.monotonic
_REPLY = "\x00reply"  # a point's entry for the model's reply: no record entry is named so


_Held = tuple[tuple[str | None, int, int], ...]


def _new(messages: list[Message], held: _Held) -> list[Message]:
    """What the session lacks: the model's replies it has, and a stand-in (a placeholder, a summary)
    stands for what it holds or a restart already sent."""
    have = {(n, h) for n, h, _ in held}
    return [
        m
        for m in messages
        if m.role != "assistant" and not m.folded and (m.name, hash(m.content)) not in have
    ]


def _prefix(held: _Held, view: list[Message]) -> int | None:
    """How many of the view's messages a point holds as they are, in order, or None when the view
    changed inside what it holds. A reply matches the model's turn that recorded it."""
    if len(held) > len(view):
        return None
    for (name, h, _), m in zip(held, view, strict=False):
        reply = m.role == "assistant" and name == _REPLY and h == hash(m.content)
        if (name, h) != (m.name, hash(m.content)) and not reply:
            return None
    return len(held)


def _beyond(view: list[Message], held: _Held) -> int:
    """The characters a session holds beyond the view: what it holds that the view no longer shows,
    less the stand-ins the view shows in their place."""
    shown = Counter((m.name, hash(m.content)) for m in view)
    replies = Counter(hash(m.content) for m in view if m.role == "assistant")  # two alike are two
    have = {(n, h) for n, h, _ in held}
    gone = 0
    for n, h, c in held:
        pool, key = (replies, h) if n == _REPLY else (shown, (n, h))
        if pool[key] > 0:
            pool[key] -= 1
        else:
            gone += c
    return gone - sum(
        len(m.content) for m in view if m.folded and (m.name, hash(m.content)) not in have
    )


def _named(held: _Held) -> dict[str, int]:
    return {name: h for name, h, _ in held if name is not None and name != _REPLY}


def _prompt(messages: list[Message]) -> str:
    """A start's prompt: the conversation as a transcript when it has the model's turns, else plain."""
    return (
        _transcript(messages) if any(m.role == "assistant" for m in messages) else _plain(messages)
    )


def _refuse_images(messages: list[Message], error: type[RuntimeError]) -> None:
    """Refuses a view that holds an image before anything is started: the program is handed text, and an
    image left out would be answered for as if it had been seen (ADR-0158 D7)."""
    if any(m.parts for m in messages):
        raise error(
            "the conversation holds an image, and this backend hands its program text alone"
        )


def _plain(messages: list[Message]) -> str:
    """The messages' text alone, or their transcript when that text would begin with a slash: the program
    takes such a prompt, white space before it or not, for a command of its own."""
    text = "\n\n".join(m.content for m in messages)
    return _transcript(messages) if re.match(r"[\s\ufeff]*/", text) else text


def _transcript(messages: list[Message]) -> str:
    """The view as one prompt. Each entry keeps its role, so the model reads it as the conversation it is."""
    parts = []
    for m in messages:
        label = {"user": "USER", "assistant": "ASSISTANT", "system": "SYSTEM"}.get(
            m.role, m.role.upper()
        )
        parts.append(f"<{label}>\n{m.content}\n</{label}>")
    parts.append("<ASSISTANT>")
    return "\n\n".join(parts)
