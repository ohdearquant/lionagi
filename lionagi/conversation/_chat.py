"""One chat of a Branch, as one run of its actor (ADR-0158 D3 and D4).

The calls on one Branch run one at a time, each from its admission until what it adds to the Branch is
added. A chat opens a run, compiles the conversation into the run's first entries, and is answered by the
model's reply. Whatever ends it is on the run's row.
"""

from __future__ import annotations

import inspect
import threading
import time
from collections.abc import AsyncIterator, Iterable, Mapping
from contextlib import asynccontextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from lionagi._errors import ExecutionError
from lionagi.protocols.generic import Log
from lionagi.protocols.messages import (
    AssistantResponse,
    AssistantResponseContent,
    Instruction,
    MessageRole,
)
from lionagi.runtime.actor import Actor, Message, Prepared, Profile, ReplyError, Run, RunRequest
from lionagi.runtime.record import Entry, Kind
from lionagi.runtime.runstore import StoreError

from ._compile import Compiled, compile_chat
from ._notices import Notices
from .model import iModel

if TYPE_CHECKING:
    from .branch import Branch

__all__ = ("Admission", "Held", "admitted", "chat")

_PLAIN = Profile("chat", language="plain")


class Admission:
    """One independent call on a Branch, with the calls made inside it. `run` is the call's run once that is
    open; a chat made inside the call is a step of that run and does not wait for the call it is part of."""

    __slots__ = ("_lock", "branch", "calls", "run", "steps")

    def __init__(self, branch: Branch) -> None:
        self.branch = branch
        self.run: str | None = None
        self.calls = 0  # running now, on whatever thread
        self.steps = 0
        self._lock = threading.Lock()

    def step(self) -> dict[str, Any] | None:
        """Where the next run stands in this one, or None when it is this one."""
        if self.run is None:
            return None
        with self._lock:
            idx, self.steps = self.steps, self.steps + 1
        return {"flow_run_id": self.run, "idx": idx, "name": _PLAIN.name}

    def enter(self) -> None:
        with self._lock:
            self.calls += 1

    def leave(self) -> None:
        """The Branch is free once every call of the admission has ended: one started inside the first may
        outlive it."""
        with self._lock:
            self.calls -= 1
            last = not self.calls
        if last:
            self.branch._turns.release()


class _Call:
    __slots__ = ("admission", "running")

    def __init__(self, admission: Admission) -> None:
        self.admission = admission
        self.running = True


# the calls the current context was entered from. A task started inside a call copies this and can outlive
# the call, so a call counts only while it runs. Branches are compared, not their ids: one rebuilt from
# another's saved form is another Branch
_INSIDE: ContextVar[tuple[_Call, ...]] = ContextVar("lionagi_branch_calls", default=())


@asynccontextmanager
async def admitted(branch: Branch) -> AsyncIterator[Admission]:
    """The admission this call is part of, or its own, which waits for the calls on the Branch before it. One
    cancelled while it waits has opened no run."""
    inside = _INSIDE.get()
    admission = next(
        (c.admission for c in inside if c.running and c.admission.branch is branch), None
    )
    if admission is None:
        await branch._turns.take()
        admission = Admission(branch)
    admission.enter()
    call = _Call(admission)
    token = _INSIDE.set((*inside, call))
    try:
        yield admission
    finally:
        _INSIDE.reset(token)
        call.running = False
        admission.leave()


@dataclass(frozen=True, slots=True)
class Held:
    """An earlier run of the Branch, and the conversation its record holds: of each entry the kind, the
    content and the messages it was compiled from, which a reply does not say."""

    run: str
    entries: tuple[tuple[Kind, Any, tuple[str, ...] | None], ...]

    def shares(self, history: Iterable[Entry]) -> int:
        """How many entries of `history`, from the first, are this run's too."""
        count = 0
        for (kind, content, messages), entry in zip(self.entries, history, strict=False):
            if kind is not entry.kind or content != entry.content:
                break
            if messages is not None and messages != entry.meta["messages"]:
                break
            count += 1
        return count


class _Watched:
    """The backend of one chat. It takes a place among its model's calls, and keeps what the backend reported
    of the call and what the call raised."""

    def __init__(self, backend: Any, model: Any) -> None:
        self.backend = backend
        self.called = False
        self.error: Exception | None = None
        self.latency_ms: float | None = None
        self.envelope: dict[str, Any] = {}
        self.reply: Any = None
        self._slots = getattr(model, "_slots", None) or nullcontext()

    def __getattr__(self, name: str) -> Any:
        return getattr(self.backend, name)

    async def __call__(self, messages: list[Message]) -> Any:
        async with self._slots:
            self.called = True
            started = time.monotonic()
            before = len(self._reported())
            try:
                reply = self.backend(messages)
                if inspect.isawaitable(reply):
                    reply = await reply
                self.reply = reply
                return reply
            except Exception as e:
                self.error = e
                raise
            finally:
                self.latency_ms = (time.monotonic() - started) * 1000
                calls = self._reported()
                self.envelope = dict(calls[-1]) if len(calls) > before else _said(self.reply)

    def _reported(self) -> list[dict[str, Any]]:
        calls = getattr(self.backend, "calls", None)
        return calls if isinstance(calls, list) else []

    @property
    def tokens(self) -> dict[str, int] | None:
        """The call's input, all of it, and its output, as the provider counted them."""
        usage = self.envelope.get("usage")
        usage = usage if isinstance(usage, dict) else {}
        read = _count(
            getattr(self.reply, "prompt_tokens", None),
            usage.get("prompt_tokens"),
            usage.get("input_tokens"),
        )
        wrote = _count(usage.get("completion_tokens"), usage.get("output_tokens"))
        if read is None and wrote is None:
            return None
        return {"input_tokens": read or 0, "output_tokens": wrote or 0}


def _said(reply: Any) -> dict[str, Any]:
    """What a backend that keeps no list of its calls says of one on the reply itself."""
    said: dict[str, Any] = {}
    if (count := getattr(reply, "prompt_tokens", None)) is not None:
        said["usage"] = {"prompt_tokens": count}
    if (cost := getattr(reply, "cost", None)) is not None:
        said["total_cost_usd"] = cost
    return said


def _count(*given: Any) -> int | None:
    return next((n for n in given if type(n) is int and n >= 0), None)


async def chat(
    branch: Branch,
    instruction: Instruction,
    *,
    progression: Iterable[Any] | None = None,
    model: Any = None,
    options: Mapping[str, Any] | None = None,
) -> AssistantResponse:
    """The model's answer to `instruction` after the messages of `progression`, or of the Branch's view.

    Neither is added to the Branch. `options` are for this call, over the model's own.
    """
    async with admitted(branch) as admission:
        model = branch.chat_model if model is None else model
        if isinstance(model, iModel):
            backend = _Watched(model.backend(options), model)
        elif options:
            raise TypeError(
                f"{', '.join(options)}: a backend given as the model takes its options when it is made"
            )
        else:
            backend = _Watched(model, model)
        notices = Notices(branch, model)
        opened: list[Run] = []

        async def prepare(run: Run) -> Prepared:
            opened.append(run)
            if admission.run is None:
                admission.run = run.id
            await notices.submitted(instruction)
            blocks = await _blocks(branch, instruction)
            # before the compile, so a handler that curates the view shapes the request it precedes
            await notices.before()
            return await _prepared(
                branch,
                compile_chat(
                    branch, instruction, progression=progression, blocks=blocks, model=model
                ),
            )

        request = RunRequest(prepare=prepare, step=admission.step())
        try:
            run = await _actor(branch).run(_PLAIN, request, backend)
        except BaseException as error:
            refused = error is backend.error or isinstance(error, ReplyError)
            if backend.called:
                _log(branch, model, opened[0], backend)
            await notices.after(
                "failed" if refused else "error",
                error=error,
                latency_ms=backend.latency_ms,
                tokens=backend.tokens,
            )
            if refused:
                raise ExecutionError(f"API call failed: {error}") from error
            raise
        finally:
            if isinstance(model, iModel):
                model.learned(backend.backend)
        await notices.after("completed", latency_ms=backend.latency_ms, tokens=backend.tokens)
        _log(branch, model, run, backend)
        branch._earlier.appendleft(_held(run))
        return _answer(branch, run, backend.envelope)


def _actor(branch: Branch) -> Actor:
    if branch._actor is None:
        branch._actor = Actor(f"branch-{branch.id}", store=branch._store)
    return branch._actor


async def _blocks(branch: Branch, instruction: Instruction) -> list[str]:
    """What the context providers have for this call. They are not asked when the Branch has no system
    message, which is where a block is shown."""
    providers = branch._context_providers
    if not providers:
        return []
    if branch.system is None:
        from lionagi.protocols.context_providers import ProviderReport

        report = ProviderReport(skipped=list(providers.names))
    else:
        report = await providers.gather(branch, instruction)
    branch._last_context_report.set(report)
    branch._last_context_report_fallback = report
    return list(report.blocks)


async def _prepared(branch: Branch, compiled: Compiled) -> Prepared:
    history = tuple(
        Entry(
            seq,
            Kind.INPUT if turn.role == "user" else Kind.TEXT,
            turn.content,
            meta={"messages": turn.messages},
        )
        for seq, turn in enumerate(compiled.history)
    )
    replays, replayed = await _replayed(branch, history)
    return Prepared(
        history=history,
        inputs=tuple(turn.content for turn in compiled.inputs),
        meta={"messages": tuple(uid for turn in compiled.inputs for uid in turn.messages)},
        replays=replays,
        replayed=replayed,
    )


async def _replayed(branch: Branch, history: tuple[Entry, ...]) -> tuple[str | None, int]:
    """The earlier run that holds most of the beginning of this conversation, and how many entries of it, so
    the store keeps them once (ADR-0158 D5). A run its store no longer holds is not named."""
    earlier = branch._earlier
    # the newest first among equals: its entries are fewest runs away
    found = sorted(((held.shares(history), held) for held in earlier), key=lambda f: -f[0])
    for count, held in found:
        if not count:
            break
        try:
            await _actor(branch).store.result(held.run)
        except StoreError as e:
            if e.kind != "not_found":
                raise
            earlier.remove(held)
        else:
            return held.run, count
    return None, 0


def _held(run: Run) -> Held:
    return Held(
        run.id,
        tuple(
            (e.kind, e.content, e.meta.get("messages"))
            for e in run.record.entries
            if e.kind in (Kind.INPUT, Kind.TEXT)
        ),
    )


def _log(branch: Branch, model: Any, run: Run, backend: _Watched) -> None:
    """One log per model call: what the backend reported of it and the ids that lead to what was sent."""
    names = {"provider": getattr(model, "provider", None), "model": getattr(model, "model", None)}
    branch._log_manager.log(
        Log(content={**names, **backend.envelope, "run": run.id, "call": run.last_call})
    )


def _answer(branch: Branch, run: Run, envelope: dict[str, Any]) -> AssistantResponse:
    text = run.output
    metadata: dict[str, Any] = {"model_response": envelope, "run": run.id}
    if not text or text.isspace():
        metadata["reply_evidence"] = {
            "text_present": bool(text),
            "tool_call": bool(envelope.get("tool_calls")),
        }
    return AssistantResponse(
        content=AssistantResponseContent(assistant_response=text),
        sender=branch.id,
        recipient=branch.user or MessageRole.USER,
        metadata=metadata,
    )
