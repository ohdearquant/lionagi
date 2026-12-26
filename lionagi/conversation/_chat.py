"""One chat of a Branch, as one run of its actor (ADR-0158 D3 and D4).

The calls on one Branch run one at a time, each from its admission until what it adds to the Branch is
added. A chat opens a run, compiles the conversation into the run's first entries, and is answered by the
model's reply. Whatever ends it is on the run's row.
"""

from __future__ import annotations

import inspect
import threading
import time
from collections import deque
from collections.abc import AsyncIterator, Iterable, Iterator, Mapping
from contextlib import asynccontextmanager, contextmanager, nullcontext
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

from . import _turns
from ._compile import Compiled, compile_chat
from ._notices import Notices
from ._slots import Slots
from .model import iModel

if TYPE_CHECKING:
    from .branch import Branch

__all__ = ("Admission", "Held", "actor_of", "admitted", "chat", "inside", "lent", "working")

_PLAIN = Profile("chat", language="plain")


class Admission:
    """One independent call on a Branch, with the calls made inside it. `run` is the call's run once that is
    open; a chat made inside the call is a step of that run and does not wait for the call it is part of.
    `work` is that run while an operation drives it, which is where a tool is called. `answered` are the
    model's turns that were recorded, until the program is told of them.

    A chat's run takes no tool call. An operation made inside a chat, by a hook or a context provider, is a
    step of that chat with a run of its own, and has an admission of its own inside the chat's, `outer`."""

    __slots__ = ("_lock", "answered", "branch", "calls", "outer", "run", "steps", "work")

    def __init__(self, branch: Branch, outer: Admission | None = None) -> None:
        self.branch = branch
        self.outer = outer
        self.run: str | None = None
        self.work: Run | None = None
        self.answered: deque[_turns.Turn] = deque()
        self.calls = 0  # running now, on whatever thread
        self.steps = 0
        self._lock = threading.Lock()

    def step(self, name: str) -> dict[str, Any] | None:
        """Where the next run stands in this one, or None when it is this one."""
        if self.run is None:
            return None
        with self._lock:
            idx, self.steps = self.steps, self.steps + 1
        return {"flow_run_id": self.run, "idx": idx, "name": name}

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
    the program makes while it handles an item waits for those it made then. One cancelled while it waits has
    opened no run."""
    admission, turns = inside(branch), nullcontext()
    if admission is None and branch._lent:
        admission, turns = branch._lent[-1]
    if admission is None:
        await branch._turns.take()
        admission = Admission(branch)
    held = admission.outer or admission  # the one that holds the Branch
    held.enter()
    try:
        async with turns:
            with _entered(admission):
                yield admission
    finally:
        held.leave()


def inside(branch: Branch) -> Admission | None:
    """The admission the current context is in on `branch`, the innermost."""
    for call in reversed(_INSIDE.get()):
        if call.running and call.admission.branch is branch:
            return call.admission
    return None


@contextmanager
def _entered(admission: Admission) -> Iterator[None]:
    call = _Call(admission)
    token = _INSIDE.set((*_INSIDE.get(), call))
    try:
        yield
    finally:
        _INSIDE.reset(token)
        call.running = False


@contextmanager
def lent(admission: Admission) -> Iterator[None]:
    """While the program handles an item an operation gave it, a call on the Branch is part of that operation,
    whichever task makes it: the operation waits for the program, and the program may wait for the task. Such
    calls take turns among themselves."""
    held, item = admission.branch._lent, (admission, Slots(1))
    held.append(item)
    try:
        yield
    finally:
        held.remove(item)


@contextmanager
def working(admission: Admission, run: Run) -> Iterator[Admission]:
    """The admission of the calls made while an operation drives `run`: `admission`, or one inside it when that
    is a chat's."""
    if admission.run is not None:
        admission = Admission(admission.branch, admission.outer or admission)
    admission.run, admission.work = run.id, run
    try:
        with _entered(admission):
            yield admission
    finally:  # one started in it may outlive it, and the run takes no more calls
        admission.work = None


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
    submitted: bool = True,
    record: bool = False,
) -> AssistantResponse:
    """The model's answer to `instruction` after the messages of `progression`, or of the Branch's view.

    `options` are for this call, over the model's own. `submitted` says the instruction is a person's or a
    program's own words, which the hook bus is told once. With `record`, the instruction and the answer are
    the Branch's next two messages once there is an answer, and `on_turn` is told of both.
    """
    async with admitted(branch) as admission:
        alone = admission.run is None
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
            if submitted:
                await notices.submitted(instruction)
            if record:
                await _turns.asked(branch, admission, instruction)
            blocks = await _blocks(branch, instruction)
            # before the compile, so a handler that curates the view shapes the request it precedes
            await notices.before()
            return await _prepared(
                branch,
                compile_chat(
                    branch, instruction, progression=progression, blocks=blocks, model=model
                ),
            )

        request = RunRequest(prepare=prepare, step=admission.step(_PLAIN.name))
        try:
            run = await actor_of(branch).run(_PLAIN, request, backend)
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
        answer = _answer(branch, run, backend)
        if record:
            await branch.msgs.a_add_message(instruction=instruction)
            await branch.msgs.a_add_message(assistant_response=answer)
            _turns.answered(branch, admission, answer, model)
            if alone:  # else the operation it is part of tells, when the turn is over
                await _turns.over(branch, admission)
        return answer


def actor_of(branch: Branch) -> Actor:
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
            await actor_of(branch).store.result(held.run)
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


def _answer(branch: Branch, run: Run, backend: _Watched) -> AssistantResponse:
    text, envelope = run.output, backend.envelope
    metadata: dict[str, Any] = {"model_response": envelope, "run": run.id}
    if getattr(backend.reply, "limited", False):
        metadata["stopped_at_output_limit"] = True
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
