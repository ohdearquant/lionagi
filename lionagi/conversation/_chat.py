"""One chat of a Branch, as one run of its actor (ADR-0158 D3 and D4).

The calls on one Branch run one at a time, each from its admission until what it adds to the Branch is
added. A chat opens a run, compiles the conversation into the run's first entries, and is answered by the
model's reply. Whatever ends it is on the run's row.
"""

from __future__ import annotations

import inspect
import threading
import time
from asyncio import CancelledError
from collections import deque
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Iterable,
    Iterator,
    Mapping,
    Sequence,
)
from contextlib import asynccontextmanager, contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass
from itertools import takewhile
from typing import TYPE_CHECKING, Any

from lionagi._errors import ExecutionError, InputTokenCapError, RequestRefusedError
from lionagi.protocols.messages import (
    AssistantResponse,
    AssistantResponseContent,
    Instruction,
    MessageRole,
)
from lionagi.runtime.actor import (
    Actor,
    JobError,
    Message,
    Prepared,
    Profile,
    Reply,
    Run,
    RunRequest,
    Stopped,
)
from lionagi.runtime.parts import AnswerPart
from lionagi.runtime.record import Entry, Kind, is_head, whole_text
from lionagi.runtime.runstore import InMemoryRunStore, StoreError

from . import _turns
from ._compile import Compiled, compile_chat
from ._slots import Slots
from ._turns import Notices
from .model import iModel

if TYPE_CHECKING:
    from lionagi.runtime.runstore import RunStore

    from ._operation import Feed
    from .branch import Branch

__all__ = (
    "Admission",
    "BeforeModelFn",
    "Held",
    "Watched",
    "actor_of",
    "admitted",
    "answer_of",
    "backend_of",
    "chat",
    "entered",
    "failed",
    "held",
    "inside",
    "joined",
    "lent",
    "opening",
    "store_of",
    "working",
)

_PLAIN = Profile("chat", language="plain")
_KINDS = {
    "system": Kind.SYSTEM,
    "user": Kind.INPUT,
    "assistant": Kind.TEXT,
    "tool": Kind.RESULT,
}

# asked before each request to a model, with the run it is in, the model and what it would be sent: None lets
# it go, and a text refuses it
BeforeModelFn = Callable[[Run, Any, Sequence[Message]], str | None | Awaitable[str | None]]


class Admission:
    """One independent call on a Branch, with the calls made inside it. `run` is the call's run once that is
    open; a chat made inside the call is a step of that run and does not wait for the call it is part of.
    `work` is that run while an operation drives it, which is where a tool is called. `answered` are the
    model's turns that were recorded, until the program is told of them. `asking` is the place among its
    model's calls that a turn under way holds, when the model may call tools in it: it lends that to the calls
    it waits for.

    A chat's run takes no tool call. An operation made inside a chat, by a hook or a context provider, is a
    step of that chat with a run of its own, and has an admission of its own inside the chat's, `outer`."""

    __slots__ = (
        "_lock",
        "answered",
        "asking",
        "branch",
        "calls",
        "outer",
        "run",
        "steps",
        "work",
    )

    def __init__(self, branch: Branch, outer: Admission | None = None) -> None:
        self.branch = branch
        self.outer = outer
        self.run: str | None = None
        self.work: Run | None = None
        self.answered: deque[_turns.Turn] = deque()
        self.asking: Slots | None = None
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
# those whose items the program handles in the current context. A generator runs in the context of its reader,
# so what the program does with an item sees this, and a task it starts then
_HANDLING: ContextVar[tuple[_Call, ...]] = ContextVar("lionagi_branch_items", default=())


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
            with entered(admission):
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
def entered(admission: Admission) -> Iterator[None]:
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
    held, item, call = admission.branch._lent, (admission, Slots(1)), _Call(admission)
    held.append(item)
    _HANDLING.set((*_HANDLING.get(), call))
    try:
        yield
    finally:  # maybe in another context, that of whoever closes the generator
        held.remove(item)
        call.running = False
        _HANDLING.set(tuple(call for call in _HANDLING.get() if call.running))


def _places(slots: Slots) -> Iterable[Slots]:
    """The places among `slots` of the turns that wait for a call made here: one that a tool of the turn makes,
    or the program as it handles an item of the turn's run."""
    around = (call.admission.asking for call in (*_INSIDE.get(), *_HANDLING.get()) if call.running)
    return (place for place in around if place is not None and place.whole is slots)


@contextmanager
def working(admission: Admission, run: Run) -> Iterator[Admission]:
    """The admission of the calls made while an operation drives `run`: `admission`, or one inside it when that
    is a chat's."""
    if admission.run is not None:
        admission = Admission(admission.branch, admission.outer or admission)
    admission.run, admission.work = run.id, run
    try:
        with entered(admission):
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
            if messages is not None and messages != entry.meta["messages"]:
                break
            if kind is not entry.kind or content != entry.content:
                break
            count += 1
        return count


class Watched:
    """The backend of one run. It asks the Branch's `before_model` hooks, takes a place among its model's calls,
    and keeps what the backend reported of the call and what the call raised. `admission` is that of a run
    whose model may call tools. Its turn waits for them, and lends its place to one call at a time that they
    make to the same model."""

    def __init__(self, backend: Any, model: Any, branch: Branch) -> None:
        self.backend = backend
        # the store names a call after it when the backend names no model
        self.__name__ = getattr(backend, "__name__", None) or type(backend).__name__
        self.run: Run | None = None
        self._branch, self._model = branch, model
        self.admission: Admission | None = None
        self.error: Exception | None = None
        # who is given an answer as it is written
        self.on_part: Callable[[AnswerPart], None] | None = None
        self.latency_ms: float | None = None
        self.envelope: dict[str, Any] = {}
        self.reply: Any = None
        self._slots: Slots | None = getattr(model, "_slots", None)

    def __getattr__(self, name: str) -> Any:
        return getattr(self.backend, name)

    async def __call__(self, messages: list[Message]) -> Any:
        self.reply, self.envelope, self.latency_ms = None, {}, None  # those of the call before
        await self._allowed(messages)  # before it takes a place: a hook may wait for a person
        slots, admission = self._slots, self.admission
        if slots is None:
            return await self._call(messages)
        place = await slots.take(_places(slots))
        if admission is None:
            try:
                return await self._call(messages)
            finally:
                place.release()
        admission.asking = lent = place.lend()
        try:
            return await self._call(messages)
        finally:
            lent.end()

    async def _allowed(self, messages: list[Message]) -> None:
        """Raises what the first hook says that refuses the request. A hook cannot change what is sent: a
        `Message` is frozen, and so is all it holds."""
        shown = tuple(messages)
        for hook in (*self._branch._shared[2], *self._branch._model_befores):
            try:
                said = hook(self.run, self._model, shown)
                if inspect.isawaitable(said):
                    said = await said
            except Exception as e:
                raise RequestRefusedError(f"{_name(hook)} failed, {type(e).__name__}") from e
            if said is None:
                continue
            if not isinstance(said, str):  # maybe a True for yes: it is not guessed
                said = f"{_name(hook)} returned a {type(said).__name__}, not None or a text"
            raise RequestRefusedError(said)

    async def _call(self, messages: list[Message]) -> Any:
        started = time.monotonic()
        before = len(self._reported())
        try:
            if self.on_part is not None and self.streams:
                reply = self.backend(messages, on_part=self.on_part)
            else:
                reply = self.backend(messages)
            if inspect.isawaitable(reply):
                reply = await reply
            if isinstance(reply, str) and (whole := whole_text(reply)) is not reply:
                limited = getattr(reply, "limited", False) is True
                told = (getattr(reply, name, None) for name in ("prompt_tokens", "cost"))
                reply = Reply(whole, *told, limited)
            self.reply = reply
            return reply
        except Exception as e:
            self.error = e
            raise
        finally:
            self.latency_ms = (time.monotonic() - started) * 1000
            calls = self._reported()
            self.envelope = dict(calls[-1]) if len(calls) > before else _said(self.reply)

    @property
    def streams(self) -> bool:
        """Whether the backend can give an answer as it is written."""
        return getattr(self.backend, "parts", False) is True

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


def _name(hook: Any) -> str:
    return getattr(hook, "__name__", type(hook).__name__)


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


def backend_of(model: Any, options: Mapping[str, Any] | None, **run: Any) -> Any:
    """A backend for one run of `model`, which may be a backend itself. `run` is what `iModel.backend` takes."""
    if isinstance(model, iModel):
        return model.backend(options, **run)
    if options:
        raise TypeError(
            f"{', '.join(options)}: a backend given as the model takes its options when it is made"
        )
    return model


async def opening(
    branch: Branch,
    admission: Admission,
    instruction: Instruction,
    notices: Notices,
    *,
    model: Any,
    progression: Iterable[Any] | None = None,
    record: bool = False,
    feed: Feed | None = None,
) -> Prepared:
    """What a run of the Branch is shown first. `on_turn` is told of an instruction that is recorded. A program
    that follows the run is given it as soon as it is on the Branch."""
    if record:
        await _turns.asked(branch, admission, instruction)
    if feed is not None:
        branch.msgs.add(instruction)
        feed.put(instruction)
        if not await feed.taken():  # the model is not asked
            text = _turns.words(instruction)
            return Prepared(inputs=(text,) if text else ())
        shown = branch.progression if progression is None else progression
        progression = [uid for uid in shown if uid != instruction.id]
    blocks = await _blocks(branch, instruction)
    # before the compile, so a handler that curates the view shapes the request it precedes
    notices.before()
    return await _prepared(
        branch,
        compile_chat(branch, instruction, progression=progression, blocks=blocks, model=model),
    )


def failed(backend: Watched, notices: Notices, error: BaseException) -> bool:
    """Tells of what ended a run, and says whether the model's call failed rather than something of ours."""
    refused = error is backend.error
    notices.after(
        "failed" if refused else "error",
        error=error,
        latency_ms=backend.latency_ms,
        tokens=backend.tokens,
    )
    return refused


def over_tokens(run: Run | None, error: BaseException) -> dict[str, Any] | None:
    """The details of an error that says the model was not asked, because the conversation is over the tokens
    it takes. None for any other error."""
    first = isinstance(error, JobError) and error.reason == "context"
    if not first and getattr(error, "over_ceiling", False) is not True:
        return None
    return {"reason": "context", "turns": run.turn - 1}


def call_failed(error: BaseException, over: dict[str, Any] | None) -> ExecutionError:
    """What a program is raised for a model's call that failed. `over` is what `over_tokens` says of the error.
    `details["status"]` is the HTTP status a server refused it with, and `details["declined"]` is True where the
    model declined to answer."""
    kind = ExecutionError if over is None else InputTokenCapError
    status = getattr(error, "status", None)
    if over is None and isinstance(status, int):
        over = {"status": status}
    elif over is None and getattr(error, "declined", False) is True:
        over = {"declined": True}
    return kind(f"API call failed: {error}", details=over)


async def chat(
    branch: Branch,
    instruction: Instruction,
    *,
    progression: Iterable[Any] | None = None,
    model: Any = None,
    options: Mapping[str, Any] | None = None,
    record: bool = False,
    feed: Feed | None = None,
) -> AssistantResponse:
    """The model's answer to `instruction` after the messages of `progression`, or of the Branch's view.

    `options` are for this call, over the model's own. With `record`, the instruction and the answer are the
    Branch's next two messages once there is an answer, and `on_turn` is told of both. With `feed` too, the
    instruction is there before the model is asked, and the feed's program is given each. There is no answer
    when it closes the feed instead of taking one.
    """
    async with admitted(branch) as admission:
        model = branch.chat_model if model is None else model
        backend = Watched(backend_of(model, options), model, branch)
        notices = Notices(branch, model)
        opened: list[Run] = []

        async def prepare(run: Run) -> Prepared:
            opened.append(run)
            backend.run = run
            if admission.run is None:
                admission.run = run.id
            if feed is not None:
                feed.admission, feed.cut = admission, run.interrupt
                backend.on_part = feed.put if feed.parts else None
            return await opening(
                branch,
                admission,
                instruction,
                notices,
                model=model,
                progression=progression,
                record=record,
                feed=feed,
            )

        request = RunRequest(prepare=prepare, step=admission.step(_PLAIN.name))
        try:
            run = await actor_of(branch, runs=True).run(
                _PLAIN, request, backend, stop=lambda: feed is not None and feed.over()
            )
        except BaseException as error:
            ran = opened[0] if opened else None
            if failed(backend, notices, error):
                raise call_failed(error, over_tokens(ran, error)) from error
            raise
        finally:
            if isinstance(model, iModel):
                model.learned(backend.backend)
        if isinstance(run.outcome, Stopped):
            # says nothing when the model was not asked
            notices.after("error", error=CancelledError(), latency_ms=backend.latency_ms)
            return None
        notices.after("completed", latency_ms=backend.latency_ms, tokens=backend.tokens)
        branch._earlier.appendleft(held(run))
        answer = answer_of(branch, run.id, backend, run.output)
        if record:
            if feed is None:
                branch.msgs.add(instruction)
            branch.msgs.add(answer)
            _turns.answered(branch, admission, answer, model)
            if admission.work is None:  # else the operation tells, when the turn is over
                await _turns.over(branch, admission)
        if feed is not None:
            feed.put(answer)
        return answer


def store_of(branch: Branch) -> RunStore:
    """Where the runs of a Branch go: its own store, else its Session's, else one in memory."""
    if branch._store is not None:
        return branch._store
    return InMemoryRunStore() if branch._store_from is None else branch._store_from()


def actor_of(branch: Branch, *, runs: bool = False) -> Actor:
    """The actor of a Branch, made when it is first asked for. `runs` is for a call that opens a run, after
    which the Branch keeps its store. Until then it takes the one of the Session it joins."""
    if branch._actor is None:
        branch._actor = Actor(
            f"branch-{branch.id}", privileges=branch._privileges, store=store_of(branch)
        )
        joined(branch)
    if runs:
        branch._ran = True
    return branch._actor


def joined(branch: Branch) -> None:
    """Gives the actor of a Branch the hooks of the Session it is in, which are asked before its own, and tells
    that Session what the actor's bus hears (ADR-0161). A Branch in none is heard by its own bus alone."""
    branch._actor.shared = branch._shared[:2]
    if branch._unheard is not None:
        branch._unheard()
    hears = branch._heard_by
    branch._unheard = None if hears is None else branch._actor.bus.subscribe("*", hears)


async def _blocks(branch: Branch, instruction: Instruction) -> list[tuple[str, str]]:
    """What the context providers have for this call: the name of each and its text."""
    providers = branch._context_providers
    if not providers:
        return []
    report = await providers.gather(branch, instruction)
    branch._last_context_report.set(report)
    branch._last_context_report_fallback = report
    names = (one["provider_name"] for one in report.fired)
    return list(zip(names, report.blocks, strict=True))


async def _prepared(branch: Branch, compiled: Compiled) -> Prepared:
    history = tuple(
        Entry(
            seq,
            _KINDS[turn.role],
            turn.content,
            alias=f"earlier{seq}" if turn.role == "tool" else None,
            meta={"messages": turn.messages} | ({"head": True} if turn.role == "system" else {}),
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


def held(run: Run) -> Held:
    """The conversation it began with, and of a chat the answer too."""
    said = takewhile(lambda e: e.kind is not Kind.SYSTEM or is_head(e), run.record.entries)
    return Held(run.id, tuple((e.kind, e.content, e.meta.get("messages")) for e in said))


def answer_of(branch: Branch, run: str, backend: Watched, text: str) -> AssistantResponse:
    """The message that keeps `text`, what the reply says to a reader."""
    said, envelope = backend.reply, backend.envelope
    metadata: dict[str, Any] = {"model_response": envelope, "run": run}
    if getattr(backend.reply, "limited", False):
        metadata["stopped_at_output_limit"] = True
    if not said or said.isspace():
        metadata["reply_evidence"] = {
            "text_present": bool(said),
            "tool_call": bool(envelope.get("tool_calls")),
        }
    return AssistantResponse(
        content=AssistantResponseContent(assistant_response=text),
        sender=branch.id,
        recipient=branch.user or MessageRole.USER,
        metadata=metadata,
    )
