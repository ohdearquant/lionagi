"""Claude Code as a backend (lionagi ADR-0157 D6), restored from lion1's (lion1 ADR-0009).

`ClaudeCode` is the chat-completion shape: one `claude -p` per turn, `--max-turns 1`, so the only way
the model acts is LNDL in its text and every command goes through the runtime's handlers.

`ClaudeCodeSession` is that shape on one resumed CLI session: each turn sends only what the view
gained since the last, so the provider's prompt cache can hit on the unchanged prefix. Built with an
`actor`, it acts: each call opens a `ToolServer` for the run and turn it serves and hands the program
that server's MCP configuration, so the model calls the actor's handlers inside the call, and each
call lands on the run's record through `Actor.call`, checked as any command is.

Both start the program with its built-in tools off (`--tools ''`), `--setting-sources ''` and
`--strict-mcp-config`, so the turn's server is the only tool channel it has. Without the second the
CLI loads every CLAUDE.md and settings file it can find, measured at 34k cached input tokens per call
against 3.9k without. Without the third the account's claude.ai-connected MCP servers stay in the
request even under `--tools ''`, and a model given any tool can emit a tool call (measured: Sonnet
invented a `grep` tool it was never given). The program's pre-tool hook is not used: with its
built-in tools off, every tool call reaches the turn's server and is checked where the handler runs.
The flags leave two things on, which `_SWITCHES` turns off in the child's environment: the advisor, a
second model the first may hand the whole conversation to, and tool search, which holds tools back from
the request until the model searches for them (ADR-0157 Amendment 5).

Before any prompt goes out a backend reads the program's release and refuses one `MEASURED` does not
name. It reads the file the program's path names with every link followed, starts that file and no
other, and reads the release again whenever the path comes to name another file or the file there is
replaced (an updater repoints the link), so no call starts a release that was not read, short of a
file replaced between that look at its identity and the start: a window the check does not close.
A release is measured through a backend built with `unmeasured=True`, which notes the release on every
call, then added to `MEASURED`: the model is asked for its tools and told to use each of the program's
own, with a control that leaves them on (ADR-0157 Amendment 4).

The child's environment is the one the backend is given, and with none a short list of this
process's (`_ENV_KEPT`: its home, user, path, shell, temporary directory, locale and time zone): a
provider key in this process would otherwise be used ahead of the program's own login, and the
parent's other variables would reach the program (ADR-0157 D6, ADR-0142). `_SWITCHES` is set over either.

A call that asks its program to start and fails lands on `calls` as a failed envelope before the
error is raised: the CLI's own result envelope when it printed one (a refused turn carries its cost),
else one whose cost is unknown, whatever failed (the start itself, output that is not text or holds
no result object, a figure that is not a number). A call refused before its program is asked to start
(a release not measured, a run the actor does not hold, tools that cannot be offered, a server that
cannot open) leaves nothing on `calls` and its session as it was. The error carries the CLI's whole
detail; the copy on `calls` keeps its head and tail within `_DIAGNOSTIC_CHARS` characters, counting what it left out. A session whose call failed or was
cancelled starts over from the view at its next call, and never goes on in a thread that call
touched.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import math
import os
import re
import shutil
import signal
import time
import uuid
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from lionagi.backends.mcp_server import ToolServer, ToolServerError
from lionagi.runtime.actor import Actor, Message, Reply, SessionPlan

__all__ = ("MEASURED", "ClaudeCode", "ClaudeCodeError", "ClaudeCodeSession")

# the program's releases whose tools were measured through this backend as built: the model offered
# only the turn's server tools, called by name with no tool search between. Every other release is
# refused before any prompt, so each upgrade stops the backend until its release is measured
# (lion1 ADR-0009 S22, S23). 2.1.353 was also measured with no environment given (2026-12-21):
# started under `_ENV_KEPT` alone with the fixed flags, it found its login through the home
# directory with no provider key and answered one turn. What the model was offered is all that was
# measured: it was not told to use the program's own tools, and no control left them on, so 2.1.353 is
# still to be measured as ADR-0157 Amendment 4 has it, and no release is added before it passes or is
# taken out
MEASURED: tuple[str, ...] = ("2.1.353",)


class ClaudeCodeError(RuntimeError):
    def __init__(self, message: str, envelope: dict | None = None) -> None:
        super().__init__(message)
        self.envelope = (
            envelope  # the CLI's result envelope, minus the text, when a failed call printed one
        )


@dataclass
class _Release:
    """The program's release as a backend read it: the file it was read from and that file's
    identity then (`_identity`), and None on a release `MEASURED` names, else the note every call
    carries. Each call resolves the program's path again, reads the release again when the file
    differs, and is handed the file read, which it starts in place of the path."""

    seen: tuple[str, tuple[int, ...]] | None = None
    note: str | None = None

    async def check(
        self, cli: str, env: dict[str, str] | None, unmeasured: bool
    ) -> tuple[str, str | None]:
        found = _identity(cli)
        if found != self.seen:
            self.note = await _measured(found[0], env, unmeasured)
            self.seen = found
        return found[0], self.note


@dataclass
class ClaudeCode:
    """One `claude -p` per turn on the whole view, keeping no session."""

    model: str | None = None  # None: the CLI's default
    cli: str | None = None
    timeout: float = 300.0
    # the child's whole environment: the host's to set to its own login and nothing else (ADR-0142).
    # None: `_ENV_KEPT` of this process's, which holds no credential
    env: dict[str, str] | None = None
    unmeasured: bool = False  # lets a release `MEASURED` does not name through, noted on every call
    calls: list[dict] = field(
        default_factory=list
    )  # the CLI's result envelope per call, minus the text
    _release: _Release = field(default_factory=_Release, repr=False)

    def __post_init__(self) -> None:
        self.cli = self.cli or shutil.which("claude")
        if not self.cli:
            raise ClaudeCodeError("claude CLI not found on PATH")

    async def __call__(self, messages: list[Message]) -> Reply:
        program, note = await self._release.check(self.cli, self.env, self.unmeasured)
        system = messages[0].content if messages and messages[0].role == "system" else ""
        prompt = _transcript(messages[1:] if system else messages)
        args = ["--max-turns", "1"]
        if system:
            args += ["--system-prompt", system]
        try:
            text, envelope = await _exec(
                program, args, prompt, model=self.model, timeout=self.timeout, env=self.env
            )
        except ClaudeCodeError as e:
            failed = {**(e.envelope or {"total_cost_usd": None}), "error": _clipped(str(e))}
            self.calls.append(_noted(failed, note))
            raise
        except asyncio.CancelledError:
            self.calls.append(_noted({"total_cost_usd": None, "error": _CANCELLED}, note))
            raise
        self.calls.append(_noted(envelope, note))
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
    home: each prompt and reply, one file per session and so one per fork. This backend removes none
    of them; whoever runs it owns that directory."""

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
    unmeasured: bool = False  # lets a release `MEASURED` does not name through, noted on every call
    calls: list[dict] = field(default_factory=list)
    # the turns a restart the view asks for must repay itself in: the characters it frees, read on each
    # of them, against the characters it writes again at a cache write's price (_write_over_read reads)
    payback: int = 10
    # a prompt count and the characters it stood in, from a session before this backend's (a resumed
    # chat's last call): the first start's figure stands on it; each start after sets its own
    base: tuple[int, int] | None = None
    session_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    sent: dict[str, int] = field(default_factory=dict)  # entry name -> hash of what the session got
    restarts: int = 0  # sessions started over because the view changed under them, or a call failed
    _last: dict | None = field(default=None, repr=False)
    _system: str | None = field(default=None, repr=False)
    _points: list[_Point] = field(default_factory=list, repr=False)  # the current session's last
    _failed: bool = field(default=False, repr=False)  # the current session's last call failed
    _run: str | None = field(default=None, repr=False)  # the record the current session serves
    _runs: dict[str, dict] = field(default_factory=dict, repr=False)  # the other records' sessions
    _release: _Release = field(default_factory=_Release, repr=False)

    def __post_init__(self) -> None:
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
        program, note = await self._release.check(self.cli, self.env, self.unmeasured)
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
            # run on this backend. It gets its own session; nothing is treated as sent.
            self.session_id, self.sent, self._last, self._points = str(uuid.uuid4()), {}, None, []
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
        sid = self.session_id if step.kind == "start" else str(uuid.uuid4())
        if step.base is None:
            args += ["--session-id", sid]
            if system:
                args += ["--system-prompt", system]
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
                    env=self.env,
                    persist=True,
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
                self.calls.append(_noted({"total_cost_usd": None, "error": _clipped(str(e))}, note))
                self._over(run, points)
                raise
            failed, envelope = e, e.envelope
        except asyncio.CancelledError:
            self.calls.append(_noted({"total_cost_usd": None, "error": _CANCELLED}, note))
            self._over(run, points)
            raise
        # over a resumed session the CLI's cost and api time accumulate along the forks, its usage does
        # not: the share is read against the point resumed
        call = {
            **_delta(envelope, prev),
            "prompt_chars": (step.base.chars if step.base else 0) + len(prompt),
        }
        self.calls.append(
            _noted(call if failed is None else {**call, "error": _clipped(str(failed))}, note)
        )
        if failed is not None:
            self._over(run, points)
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
        points[:] = [p for p in points if now - p.read < _CACHE_TTL_S and server is None] + [point]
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

    def _over(self, run: str | None, points: list[_Point]) -> None:
        """The session a failed or cancelled call served starts over at the run's next call, from the
        whole view, in a session of its own: no point it passed is gone on from."""
        points.clear()
        self._keep(
            run, {"session_id": str(uuid.uuid4()), "sent": {}, "_last": None, "_failed": True}
        )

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
            self.session_id, self.sent, self._last, self._system = str(uuid.uuid4()), {}, None, None
            self._points, self.base, self._failed = [], None, False
        self._run = run


def _noted(envelope: dict, note: str | None) -> dict:
    """A call's envelope, with the note of a release `MEASURED` does not name when there is one."""
    return {**envelope, "release": note} if note else envelope


async def _measured(cli: str, env: dict[str, str] | None, unmeasured: bool) -> str | None:
    """None for a release `MEASURED` names. Any other is refused before any prompt goes out, unless
    `unmeasured`, and then this is the note every call carries. The release is read by running the
    program as a call would run it: `MEASURED` says how a release keeps its tools, never whether
    the program the caller named is to be trusted."""
    code, out = await _version(cli, env)
    found = re.search(r"\d+\.\d+\.\d+\S*", out) if code == 0 else None
    release = found.group() if found else None
    if release is not None and release in MEASURED:
        return None
    said = (
        f"Claude Code {release}"
        if release
        else f"a CLI that printed no release ({_clipped(out)!r})"
    )
    names = ", ".join(MEASURED) or "none yet"
    note = (
        f"{said} is not a release whose tools were measured through this backend ({names}): "
        "with its built-in tools off it may still hold tools the turn did not offer"
    )
    if not unmeasured:
        raise ClaudeCodeError(
            f"{note}. Ask the model for its tools through this backend built with unmeasured=True, "
            "then add the release to MEASURED"
        )
    return note


async def _version(cli: str, env: dict[str, str] | None) -> tuple[int | None, str]:
    """`claude --version` with nothing on its stdin, within `_RELEASE_S`: its exit code, None when it
    did not end in time, and what it printed. The child is stopped on a timeout or a cancel, as a
    call's is; one that cannot start printed nothing."""
    try:
        proc = await asyncio.create_subprocess_exec(
            cli,
            "--version",
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=_child_env(env),
            start_new_session=True,
        )
    except OSError as e:
        return None, f"it could not start: {e.strerror or e}"
    try:
        out, err = await asyncio.wait_for(proc.communicate(), _RELEASE_S)
    except (TimeoutError, asyncio.CancelledError) as e:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
        await proc.wait()
        await proc.communicate()
        if isinstance(e, asyncio.CancelledError):
            raise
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
) -> tuple[str, dict]:
    argv = [cli, "-p", "--output-format", "json"]
    if not persist:
        argv.append("--no-session-persistence")
    if model:
        argv += ["--model", model]
    argv += args
    # the program's own tools off, no settings or CLAUDE.md read, and no MCP server but one the call
    # names (ADR-0157 D6): in one place and last, so no caller's arguments can leave any of them out
    # or name them again after them
    argv += ["--tools", "", "--setting-sources", "", "--strict-mcp-config"]
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=str(cwd) if cwd else None,
            env={**_child_env(env), **_SWITCHES},  # last, as the flags are
            start_new_session=True,  # the CLI's whole process group: a kill ends its children too
        )
    except OSError as e:
        raise ClaudeCodeError(f"claude could not start: {type(e).__name__}: {e}") from None
    try:
        out, err = await asyncio.wait_for(proc.communicate(prompt.encode()), timeout=timeout)
    except (TimeoutError, asyncio.CancelledError) as e:
        # the child is this backend's to stop: a cancelled task must not leave it running, nor a
        # grandchild holding the pipes open past the loop's end. The group, whether or not its leader
        # has exited: a child the leader left behind can hold the pipes open, and the drain below
        # would wait on it with no deadline
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
        await proc.wait()
        await proc.communicate()  # drains and closes the pipes the cancelled read left open
        if isinstance(e, asyncio.CancelledError):
            raise
        raise ClaudeCodeError(f"claude did not answer within {timeout}s") from None
    if proc.returncode != 0:
        # the CLI reports some failures as a JSON result on stdout with nothing on stderr: a turn the
        # model ended with stop_reason "refusal" and no text is one (seen on a code-review prompt);
        # that result carries what the call cost, so it rides on the error
        try:
            data = json.loads(out.decode(errors="replace"))
        except json.JSONDecodeError:
            data = None
        envelope = (
            {k: v for k, v in data.items() if k != "result"} if isinstance(data, dict) else None
        )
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
    if data.get("is_error"):
        envelope = {k: v for k, v in data.items() if k != "result"}
        raise ClaudeCodeError(
            f"claude reported {data.get('subtype')}: {data.get('result')}", envelope
        )
    text = data.pop("result", None)
    if not isinstance(text, str):
        raise ClaudeCodeError(f"claude's result is no text: {text!r}", data)
    return text, data


def _child_env(env: dict[str, str] | None) -> dict[str, str]:
    """The child's whole environment: `env` as given, else `_ENV_KEPT` of this process's."""
    if env is not None:
        return dict(env)
    return {name: os.environ[name] for name in _ENV_KEPT if name in os.environ}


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
# set for every call over whatever environment the child is given: what `--tools ''` leaves on, off
_SWITCHES = {"CLAUDE_CODE_DISABLE_ADVISOR_TOOL": "1", "ENABLE_TOOL_SEARCH": "false"}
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


def _plain(messages: list[Message]) -> str:
    return "\n\n".join(m.content for m in messages)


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
