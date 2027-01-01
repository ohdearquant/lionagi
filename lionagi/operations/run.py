# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""`Branch.run`: one chat, or with tools a run in which the model acts, given to the program message by message
(ADR-0159 D5)."""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import AsyncGenerator, Callable, Iterable, Mapping
from copy import deepcopy
from dataclasses import replace
from functools import partial
from itertools import count
from operator import itemgetter
from typing import TYPE_CHECKING, Any, ClassVar, Literal

from pydantic import BaseModel, RootModel, create_model

from lionagi._errors import ExecutionError, InputTokenCapError
from lionagi.conversation._chat import (
    Admission,
    Watched,
    actor_of,
    admitted,
    answer_of,
    backend_of,
    call_failed,
    chat,
    entered,
    failed,
    held,
    opening,
    over_tokens,
)
from lionagi.conversation._messages import _instruction_of
from lionagi.conversation._models import named
from lionagi.conversation._operation import Feed, LoopBreak, LoopDirective, given
from lionagi.conversation._tools import _Command, _why
from lionagi.conversation._turns import Notices, ToolCall, Turn, called, over, tell, turn_of
from lionagi.conversation.model import iModel
from lionagi.protocols.messages import ActionRequest
from lionagi.runtime import lndl
from lionagi.runtime.actor import (
    DEFAULT_HANDLERS,
    Actor,
    Handler,
    Message,
    Prepared,
    Profile,
    Run,
    RunRequest,
    Success,
)
from lionagi.runtime.parts import Parts

from ._guards import refuse_form
from .act import _act, _cut_off, _refused

if TYPE_CHECKING:
    from pydantic import JsonValue

    from lionagi.conversation._models import Model
    from lionagi.conversation.branch import Branch
    from lionagi.protocols.action.tool import Tool
    from lionagi.protocols.generic import ID
    from lionagi.protocols.messages import (
        ActionResponse,
        AssistantResponse,
        Instruction,
        RoledMessage,
        SenderRecipient,
    )
    from lionagi.runtime.bus import Event
    from lionagi.runtime.parts import AnswerPart
    from lionagi.runtime.spec import Spec

__all__ = ("run",)

logger = logging.getLogger(__name__)

_UNSAID = re.compile(r"[^A-Za-z0-9_.]")  # what a command's name does not hold
_SPENT = {
    "turns": "it has had the turns it may take",
    "idle": "one turn after the other gave neither a call nor an answer",
    "context": "the conversation is over the tokens it may hold",
    "time": "it has had the time it may take",
    "cost": "its turns have cost what they may",
}
# how a model hides what it is done with and brings it back, in a run that folds what it has read long ago
_VIEW = tuple(h for h in DEFAULT_HANDLERS if h.name.startswith("context."))


class ToolError(Exception):
    """Why a call has no result. The model reads this name before the words of it."""


def run(
    branch: Branch,
    instruction: Instruction | JsonValue = "",
    *,
    tools: str | Iterable[str] | bool | None = None,
    max_turns: int | None = None,
    time_budget: float | None = None,
    cost_budget: float | None = None,
    chat_model: Model | None = None,
    guidance: JsonValue = None,
    context: JsonValue = None,
    sender: SenderRecipient | None = None,
    recipient: SenderRecipient | None = None,
    progression: ID.IDSeq | None = None,
    images: list[Any] | None = None,
    image_detail: Literal["low", "high", "auto"] | None = None,
    response_format: type[BaseModel] | BaseModel | None = None,
    parts: bool = False,
    options: Mapping[str, Any] | None = None,
) -> AsyncGenerator[RoledMessage | AnswerPart, None]:
    """`Branch.run`: the messages of one run, each recorded before it is given, and with `parts` the text of
    each answer before its message, as it is written.

    An order left with `Branch.control` is read before a message or a part is given, a call is made and the model is
    asked. CANCEL ends the run there as closing it does, and BREAK raises `LoopBreak`."""
    options = dict(options or {})
    refuse_form(response_format, read=False)
    feed, offered = Feed(parts), _offered(branch, tools)
    model = branch.chat_model if chat_model is None else named(chat_model, made=True)
    if offered and max_turns is not None and getattr(model, "is_cli", False):
        raise ValueError(
            f"max_turns cannot hold {model.provider}: a command-line agent calls the tools inside one turn, "
            "as often as it asks for them. Leave it out; the model's timeout bounds that turn"
        )
    bounds = {"max_turns": max_turns, "time_budget": time_budget, "cost_budget": cost_budget}
    acting = (
        _Acting(branch, feed, offered, model, options, bounds, progression) if offered else None
    )
    broken: LoopBreak | None = None

    def heed() -> None:
        nonlocal broken
        order = branch.poll_control()
        if order is None or order.directive is LoopDirective.CONTINUE:
            return
        if order.directive is LoopDirective.BREAK:
            broken = LoopBreak(order.reason)
        feed.close()

    feed.heed = heed

    async def work() -> None:
        async with admitted(branch):
            asked = _instruction_of(
                instruction,
                guidance=guidance,
                context=context,
                sender=sender or branch.user or "user",
                recipient=recipient or branch.id,
                response_format=response_format,
                images=images or None,
                image_detail=image_detail or ("auto" if images else None),
            )
            if acting is None:
                await chat(
                    branch,
                    asked,
                    progression=progression,
                    model=model,
                    options=options,
                    record=True,
                    feed=feed,
                )
            else:
                await acting(asked)
            if broken is not None:
                raise broken

    return given(feed, work, close=feed.close)


def _offered(branch: Branch, tools: Any) -> list[Tool]:
    """The tools named, or all the Branch has for True."""
    if not tools:
        return []
    manager = branch._action_manager
    if tools is True:
        return list(manager.registry.values())
    found: dict[str, Tool] = {}
    for name in [tools] if isinstance(tools, str) else tools:
        if not isinstance(name, str):
            raise TypeError(
                f"run takes the names of tools the Branch has, not {name!r}: register it first"
            )
        tool = manager.registry.get(name) or manager._resolve_plugin_tool(name)
        if tool is None:
            has = ", ".join(manager.registry) or "none"
            raise ValueError(f"the Branch has no tool {name!r}; it has: {has}")
        found[name] = tool
    return list(found.values())


class _Acting:
    """One run in which the model calls tools, until a turn of it calls none.

    A call it makes is an `act` of the Branch, a step of this run: the gate, the hooks and the two
    messages are those of any call. The commands of this run take the model's words there and bring the
    result back."""

    view: tuple[Handler, ...] = _VIEW

    def __init__(
        self,
        branch: Branch,
        feed: Feed,
        tools: list[Tool],
        model: Any,
        options: Mapping[str, Any] | None,
        bounds: Mapping[str, Any],
        shown: ID.IDSeq | None = None,
    ) -> None:
        self._branch, self._feed, self._model = branch, feed, model
        self._notices = Notices(branch, model)
        self._bounds, self._shown = bounds, shown
        self._run: Run | None = None
        self._said: Turn | None = None  # the model's last turn, until its results are in
        # made since the turn before was told of, by the order they were asked for in
        self._calls: list[tuple[int, ToolCall]] = []
        self._asked = count()
        self._requested: dict[str, Event] = {}  # the commands under way, by alias
        self._unmade: list[tuple[str, dict[str, Any], str]] = []  # what no tool was called for
        self._error: Exception | None = None  # what ends the run, though a model could go on

        mine = actor_of(branch, runs=True)
        self._bus = mine.bus
        self._actor = Actor(f"{mine.name}-run", store=mine.store)
        self._actor.bus.subscribe("*", self._heard)
        self._actor.sections.append(self._between)
        self._tools: dict[str, str] = {}  # a command's name to its tool's
        specs = []
        for tool in tools:
            spec = _spec(branch._action_manager.command(tool), self._checks())
            handler = Handler(spec, partial(self._call, tool), effect=self._effect(tool))
            self._tools[self._actor.register(handler).name] = tool.function
            specs.append(spec)
        self._view = {h.name: h.spec for h in self.view}
        specs.extend(self._view.values())
        # a command-line agent with nothing to call is asked as any other chat asks it
        acts = {"specs": specs, "actor": self._actor} if specs else {}
        backend = backend_of(model, options, **acts)
        self._backend = _Backend(self._ask, backend, model, branch)

    async def __call__(self, instruction: Instruction) -> None:
        branch, model, backend = self._branch, self._model, self._backend
        async with admitted(branch) as outer:
            step = outer.step("run")
            admission = outer if step is None else Admission(branch, outer.outer or outer)
            self._feed.admission = backend.admission = admission

            async def prepare(run: Run) -> Prepared:
                self._run, backend.run, admission.run = run, run, run.id
                self._feed.cut = run.interrupt
                return await self._opening(admission, instruction)

            limit = getattr(model, "max_input_tokens", None)
            # old results leave the view well before the limit ends the run
            folds = RunRequest.view_budget
            request = RunRequest(
                prepare=prepare,
                **self._ends(),
                **self._bounds,
                context_budget=limit,
                view_budget=folds if limit is None else min(folds, limit // 2),
                step=step,
            )
            profile = Profile("run", specs=frozenset(self._tools) | self._view.keys())
            try:
                try:
                    with entered(admission):
                        run = await self._actor.run(profile, request, backend, stop=self._stop)
                except asyncio.CancelledError:
                    try:
                        await self._told()
                    except Exception:  # whoever cancelled the run waits for the cancel
                        logger.exception("on_turn failed after the run was cancelled")
                    raise
                finally:
                    if isinstance(model, iModel):
                        model.learned(backend.backend)
                    await self._told()  # the last turn, whatever came after it
            except BaseException as error:
                run, spent = self._run, over_tokens(self._run, error)
                if failed(backend, self._notices, error):
                    raise call_failed(error, spent) from error
                if spent is not None:
                    raise InputTokenCapError(
                        f"the model was not asked: the conversation is ~{run.context_figure} tokens, over "
                        f"the {run.bounds['context_budget']} it may hold",
                        details=spent,
                    ) from error
                raise
            if self._error is not None:
                raise self._error
            if self._feed.closed:  # says nothing when no turn was cut short
                cut = asyncio.CancelledError()
                self._notices.after("error", error=cut, latency_ms=backend.latency_ms)
                return
            branch._earlier.appendleft(held(run))
            self._ended(run)

    # what another kind of run does in its own way

    def _checks(self) -> bool:
        """Whether a call is checked here. The `act` that makes it checks it."""
        return False

    def _effect(self, tool: Tool) -> str:
        return self._branch._action_manager.command(tool).effect

    async def _opening(self, admission: Admission, instruction: Instruction) -> Prepared:
        return await opening(
            self._branch,
            admission,
            instruction,
            self._notices,
            model=self._model,
            progression=self._shown,
            record=True,
            feed=self._feed,
        )

    def _ends(self) -> dict[str, Any]:
        """The fields of the request that say what ends the run well."""
        return {"answer": True}

    def _ended(self, run: Run) -> None:
        if not isinstance(run.outcome, Success):
            reason = run.outcome.reason
            raise ExecutionError(
                f"the model gave no answer in {run.turn} turns: {_SPENT[reason]}",
                details={"reason": reason, "turns": run.turn},
            )

    def _keep(self, answer: AssistantResponse) -> None:
        """Records a turn of the model."""
        self._branch.msgs.add(answer)
        if self._branch._on_turn is not None:
            self._said = turn_of(answer, self._run.id, self._model)
        self._feed.put(answer)

    def _stop(self) -> bool:
        if self._error is not None:
            raise self._error
        return self._feed.over()

    async def _between(self, _: Run) -> None:
        """Before each turn, once the program has what the last one gave. The run goes on past what a section
        of its notice raises, so `_stop`, which is asked next, raises it."""
        try:
            await self._feed.taken()
            await self._told()
        except Exception as e:
            self._error = self._error or e

    async def _told(self) -> None:
        """Tells `on_turn` of the model's last turn with the calls it made, and before it of the turns that
        those calls recorded."""
        await self._refusals()
        await over(self._branch, self._feed.admission)
        turn, calls = self._said, sorted(self._calls, key=itemgetter(0))
        self._said, self._calls = None, []
        if turn is not None:
            # its text as it is by now: an answer in a form is kept in that form
            made = {"text": turn.message.response, "calls": tuple(call for _, call in calls)}
            await tell(self._branch, replace(turn, **made))

    async def _ask(self, call: Callable[[], Any]) -> Any:
        """One turn of the model, recorded before the loop reads it for commands."""
        branch, backend = self._branch, self._backend
        parts = None
        if self._feed.parts and backend.streams:
            parts = Parts(self._feed.put, lndl._BEGINS)
            backend.on_part = parts.add
        self._notices.before()
        reply = await call()
        self._notices.after("completed", latency_ms=backend.latency_ms, tokens=backend.tokens)
        if not isinstance(reply, str):
            raise TypeError(f"the backend answered a {type(reply).__name__}, not text")
        await self._refusals()  # a command-line agent's, which it made in its turn
        said = lndl.prose(reply)
        if parts is not None:
            parts.end(said)
        self._keep(answer_of(branch, self._run.id, backend, said))
        return reply

    async def _call(self, tool: Tool, request: _Given, _: Any) -> Any:
        """What a tool the model calls returns. An error of the tool is the model's to read, and any other ends
        the run."""
        place = next(self._asked)  # calls that only read are made together, and end in any order
        try:
            answer = await self._act(place, tool, request.root)
        except Exception as e:
            self._error = self._error or e
            self._run.interrupt()
            raise
        if answer is None:
            raise ToolError("the run ended before this call was made")
        call = called(answer)
        self._calls.append((place, call))
        if call.error is not None:
            raise ToolError(call.error)
        return call.result

    async def _act(
        self, place: int, tool: Tool, arguments: dict[str, Any]
    ) -> ActionResponse | None:
        """The program is given the request before the call is made, so that it can end the run instead. None
        when it did."""
        branch, feed = self._branch, self._feed
        unmade: str | None = "cancelled"  # why the call is not made, until it is
        try:
            if self._error is not None:
                unmade = "failed"
                return None
            if not await feed.taken():
                return None
            asked = ActionRequest(
                content={"function": tool.function, "arguments": arguments},
                sender=branch.id,
                recipient=tool.id,
            )
            branch.msgs.add(asked)
            feed.put(asked)
            if not await feed.taken():
                return None
            unmade = None
        except Exception as e:
            unmade = _why(e)
            raise
        finally:
            if unmade:  # `_heard` leaves the call to the `act`, and there is none
                branch._action_manager.not_made(tool.function, _written(arguments), unmade)
        try:
            await _act(branch, asked, suppress_errors=True)
        except asyncio.CancelledError:
            answer = _cut_off(branch, asked)
            self._calls.append((place, called(answer)))
            feed.put(answer)
            raise
        answer = branch.msgs.get(asked.content.action_response_id)
        feed.put(answer)
        return answer

    def _heard(self, event: Event) -> None:
        """Tells the Branch's bus what happens in the run, and keeps each command that went to no tool, for its
        name or its arguments. One that went to a tool is an `act`, which tells of the call itself."""
        told = event.payload
        # a command that moves what the model sees is no call of the conversation
        if not event.kind.startswith("command.") or told["name"] in self._view:
            self._bus.emit(event.kind, **told)
            return
        alias, name = told["alias"], told["name"]
        if event.kind == "command.requested":
            self._requested[alias] = event
            return
        requested = self._requested.pop(alias, None)  # none for one cancelled before it began
        if told["execution"] != "not executed":
            return
        if requested is not None:
            self._bus.emit(requested.kind, **requested.payload)
        self._bus.emit(event.kind, **told)
        if told["reason"] != "cancelled":
            why = self._run.record.get(alias).content.error
            self._unmade.append(
                (self._tools.get(name, name), _written(requested.payload["args"]), why)
            )

    async def _refusals(self) -> None:
        """Records them as any call that is not made: a request, and a response that says why."""
        while self._unmade:
            answer = _refused(self._branch, *self._unmade.pop(0))
            self._feed.put(self._branch.msgs.get(answer.content.action_request_id))
            self._feed.put(answer)
            self._calls.append((next(self._asked), called(answer)))


class _Backend(Watched):
    """The backend of an acting run, whose turns `ask` makes."""

    def __init__(
        self, ask: Callable[[Callable[[], Any]], Any], backend: Any, model: Any, branch: Branch
    ) -> None:
        super().__init__(backend, model, branch)
        self._ask = ask

    async def __call__(self, messages: list[Message]) -> Any:
        return await self._ask(partial(super().__call__, messages))


class _Given(RootModel[dict[str, Any]]):
    """The arguments of a call as the model wrote them."""


class _Told(BaseModel):
    """What a model is told of a tool. What it calls the tool with is handed on as it was written."""

    _checks: ClassVar[bool]

    @classmethod
    def model_validate(cls, obj: Any, **how: Any) -> Any:
        if cls._checks:
            super().model_validate(obj, **how)
        return _Given(obj)


def _spec(command: _Command, checks: bool) -> Spec:
    """What the model is told of a tool: its arguments as they are validated, and the words of its schema. Made
    once, and again when those words have changed."""
    spec, said = command.spec, command.tool.tool_schema["function"]
    words, made = command.told.get(checks, (None, None))
    if words == said:
        return made
    made = create_model(
        spec.__name__,
        __base__=(_Told, spec),
        __doc__=_line(said.get("description")),
        __module__=spec.__module__,
    )
    made._checks = checks
    name = _UNSAID.sub("_", command.tool.function)
    made.__spec_name__ = f"_{name}" if name[0].isdigit() else name
    of = said.get("parameters", {}).get("properties", {})
    for name, field in made.model_fields.items():
        field.description = _line((of.get(name) or {}).get("description")) or None
    made.model_rebuild(force=True)
    command.told[checks] = deepcopy(said), made
    return made


def _line(text: str | None) -> str:
    return " ".join((text or "").split())


def _written(value: Any) -> Any:
    """Arguments no tool was given, with a pointer in them as the model wrote it."""
    if isinstance(value, lndl.Pointer):
        return f"*{value.name}"
    if isinstance(value, dict):
        return {k: _written(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_written(v) for v in value]
    return value
