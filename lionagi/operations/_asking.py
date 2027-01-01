# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""What the operations share: a request to a model, and an answer in a form as one run of the model (ADR-0163 D5). It
may call tools in it, and has another turn as long as it has given no answer that fits."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from operator import itemgetter
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, ValidationError

from lionagi._errors import InputTokenCapError, RequestRefusedError
from lionagi.conversation._chat import Admission, chat, opening
from lionagi.conversation._messages import _instruction_of
from lionagi.conversation._turns import called
from lionagi.protocols.messages import ActionRequest
from lionagi.runtime import lndl
from lionagi.runtime.actor import Exhausted, Prepared, Run, Stopped, Success
from lionagi.runtime.spec import spec_name

from ._forms import form_of, in_form, reader
from .act import _act, _cut_off, _refused, unrecorded
from .fields import ActionRequestModel, ActionResponseModel
from .run import ToolError, _Acting, _offered
from .types import ExtractionError, HandleValidation, SchemaRejectedError, UnparsedResponse

if TYPE_CHECKING:
    from lionagi.conversation import Branch
    from lionagi.ln import AlcallParams
    from lionagi.ln.fuzzy import FuzzyMatchKeysParams
    from lionagi.protocols.action.tool import Tool
    from lionagi.protocols.messages import ActionResponse, AssistantResponse, Instruction

__all__ = ("Answer", "Calls", "Request", "ask", "no_answer", "parsed", "request_of", "turn")

logger = logging.getLogger(__name__)

_READ_THIS = (
    "Put what the text in the context says into the output. Add nothing that it does not say."
)
_WHY_CHARS = (
    800  # a validation error lists every field that is wrong; the rest of it is not shown a model
)
_KEPT = "it was not run: the program has this call and makes it itself. Answer without its result"
_CUT = (
    "the response stopped at its output token limit, so its text is incomplete and no other was asked "
    "for"
)
_ANY = 1 << 30  # calls at once, when nobody said how many


@dataclass(frozen=True, slots=True, kw_only=True)
class Request:
    """What an operation asks: the instruction, the model, the options of the request and the messages it is shown
    after, those of the Branch's view for None."""

    instruction: Instruction
    model: Any
    options: Mapping[str, Any]
    shown: Iterable[Any] | None = None


def request_of(
    branch: Branch,
    instruction: Any,
    *,
    model: Any = None,
    options: Mapping[str, Any] | None = None,
    shown: Iterable[Any] | None = None,
    sender: Any = None,
    recipient: Any = None,
    images: list[Any] | None = None,
    image_detail: str | None = None,
    **says: Any,
) -> Request:
    """`says` is what the instruction holds beside its own words. An empty value is nothing the caller gave, and would
    erase what an `Instruction` given here holds."""
    if not images and image_detail == "auto":
        image_detail = None
    says |= {"images": images, "image_detail": image_detail}
    return Request(
        instruction=_instruction_of(
            instruction,
            sender=sender or branch.user or "user",
            recipient=recipient or branch.id,
            **{name: value for name, value in says.items() if value},
        ),
        model=branch.chat_model if model is None else model,
        options=options or {},
        shown=shown,
    )


async def turn(branch: Branch, request: Request) -> str:
    """One turn of the model. What was asked and the answer are the Branch's next two messages."""
    answer = await chat(
        branch,
        request.instruction,
        progression=request.shown,
        model=request.model,
        options=request.options,
        record=True,
    )
    return answer.response


@dataclass(frozen=True, slots=True, kw_only=True)
class Calls:
    """The tools a model may call before it answers, and how they are called."""

    tools: list[str]
    params: AlcallParams
    run: bool = True  # else each call is kept for the program
    in_order: bool = False  # one after the other, as they were asked for
    suppress_errors: bool = True
    verbose: bool = False


@dataclass(frozen=True, slots=True, kw_only=True)
class Answer:
    """What came of it. `why` says what was wrong with the last turn when no turn gave an answer that fits."""

    value: BaseModel | None
    text: str  # the last turn, as the model wrote it
    message: AssistantResponse | None  # the message that keeps it
    calls: list[tuple[ActionRequestModel, ActionResponseModel | None]]
    why: str = ""
    unfit: ValidationError | None = None
    cut: bool = False  # the last turn stopped at the output limit


async def ask(
    branch: Branch,
    request: Request,
    form: type[BaseModel] | None,
    *,
    wanted: Any = None,
    params: FuzzyMatchKeysParams | dict | None = None,
    parser: Any = None,
    calls: Calls | None = None,
    turns: int = 5,
) -> Answer:
    """The answer to `request` in `form`, in at most `turns` turns. `parser`, when it is another model than the one
    asked, reads an answer that does not fit in place of a second turn. `wanted` is the form as the program named
    it."""
    asked = request.instruction
    if asked.content.response_format is not None:  # the run says what the form is
        asked.content = asked.content.with_updates(response_format=None)
    repairs = form is not None and parser is not None and parser is not request.model
    answer = await answer_in(
        form,
        branch,
        asked,
        read=None if form is None else reader(form, wanted, params, commands=calls is not None),
        calls=calls,
        model=request.model,
        options=request.options,
        shown=request.shown,
        turns=turns,
        once=repairs,
    )
    if not repairs or answer.value is not None or answer.cut:
        return answer
    wanted = form if wanted is None else wanted
    value, why, unfit = await parsed(
        branch, answer.text, wanted, params, model=parser, turns=turns - 1
    )
    if why:
        return replace(answer, why=why, unfit=unfit)
    if not isinstance(value, form):
        value = form.model_validate(value if isinstance(value, dict) else value.__dict__)
    kept_as(answer.message, value, answer.text)
    return replace(answer, value=value, why="", unfit=None)


async def parsed(
    branch: Branch,
    text: str,
    wanted: Any,
    params: FuzzyMatchKeysParams | dict | None = None,
    *,
    model: Any = None,
    turns: int = 4,
) -> tuple[Any, str, ValidationError | None]:
    """What `text` holds in the form `wanted`: as it is, or else as `model` reads it. Then why it holds none, which is
    empty when it does, and the validation error if that is the reason. No message is added to the Branch."""
    if isinstance(wanted, BaseModel):
        wanted = type(wanted)
    try:
        return in_form(text, wanted, params), "", None
    except Exception as e:
        why = _said(e)
    if not str(text or "").strip():
        return None, "the response has no text to parse", None
    if wanted is None:
        return None, why, None
    try:
        form, made = form_of(wanted)
        answer = await answer_in(
            form,
            branch,
            _instruction_of(
                _READ_THIS,
                context=[{"text": text}, {"what is wrong with it as it is": why}],
                sender=branch.user,
                recipient=branch.id,
            ),
            read=reader(form, wanted, params),
            model=model,
            shown=(),
            turns=turns,
            record=False,
        )
        if answer.value is None:
            return None, answer.why, answer.unfit
        return made(answer.value), "", None
    except (InputTokenCapError, RequestRefusedError):
        # max_input_tokens or a hook refused the request before it was sent. That is no parse failure, and
        # an unparsed text would let the caller go on as if it were.
        raise
    except Exception as e:
        if unrecorded(e):
            raise
        return None, _said(e), getattr(e, "validation_error", None)


def no_answer(
    text: str, why: str, unfit: Any, wanted: Any, otherwise: HandleValidation
) -> UnparsedResponse | None:
    """What a program gets for a `text` that holds no answer in the form it `wanted`: None, the text with the reason, or
    an error. `otherwise` says which, and every operation with a form asks here."""
    if otherwise == "return_none":
        return None
    if isinstance(wanted, BaseModel):
        wanted = type(wanted)
    name = getattr(wanted, "__name__", repr(wanted))
    kind = ExtractionError if unfit is None else SchemaRejectedError
    if otherwise == "raise":
        raise kind(
            f"Failed to parse model response into {name}: {why if unfit is None else unfit}. "
            f"Received (truncated): {str(text)[:200]!r}.",
            validation_error=unfit,
        )
    if unfit is not None:
        logger.warning(
            "the response was read but did not satisfy %s; returning its text. Validation error: %s",
            name,
            why,
        )
    return UnparsedResponse(text, failure_kind=kind.kind, validation_error=unfit, reason=why)


def _said(error: Exception) -> str:
    said = str(error).strip() or type(error).__name__
    return said if len(said) <= _WHY_CHARS else said[:_WHY_CHARS] + " …(truncated)"


async def answer_in(
    form: type[BaseModel] | None,
    branch: Branch,
    instruction: Instruction,
    *,
    read: Callable[[str], Any] | None = None,
    calls: Calls | None = None,
    model: Any = None,
    options: Mapping[str, Any] | None = None,
    shown: Iterable[Any] | None = None,
    turns: int = 5,
    once: bool = False,
    record: bool = True,
) -> Answer:
    """The model's answer to `instruction` after the messages `shown`, or those of the Branch's view, as an instance
    of `form`.

    `read` finds the answer in a turn that holds neither a command nor `OUT{}`: a value for the form, None, or a
    `ValueError` that says what is wrong. There are at most `turns` turns, and with `once` none after the first
    that gave no call and no answer that fits. Without a form there is no answer to give: the first turn that
    calls a tool or says something is the last. With `record` the instruction is on the Branch once there is a
    turn that follows it, then each turn, and each call."""
    model = branch.chat_model if model is None else model
    asking = _Answering(branch, form, read, calls, model, options, shown, turns, once, record)
    await asking(instruction)
    return asking.answer()


def kept_as(message: AssistantResponse, value: BaseModel, wrote: str) -> None:
    """The message of an answer keeps the JSON of its class, so a later turn, on any model, reads a value and not
    the command language. What the model `wrote` is beside it."""
    try:
        text = value.model_dump_json(by_alias=True)
    except (TypeError, ValueError):  # it holds what JSON does not: the model's own words stay
        return
    if wrote != text:
        message.metadata["original_text"] = wrote
        message.content.assistant_response = text
    message.metadata.pop("says_nothing", None)
    message.metadata.pop("reply_evidence", None)


class _Unread:
    """The feed of a run whose messages no program takes one by one."""

    admission: Admission | None = None
    closed = False

    def put(self, item: Any) -> None:
        pass

    async def taken(self) -> bool:
        return True

    def over(self) -> bool:
        return False

    def close(self) -> None:
        pass


class _Answering(_Acting):
    """A run that ends with an answer in a form."""

    view = ()  # it is short, and shows all of itself

    def __init__(
        self,
        branch: Branch,
        form: type[BaseModel] | None,
        read: Callable[[str], Any] | None,
        calls: Calls | None,
        model: Any,
        options: Mapping[str, Any] | None,
        shown: Iterable[Any] | None,
        turns: int,
        once: bool,
        record: bool,
    ) -> None:
        self._form, self._reader, self._how = form, read, calls
        self._name = None if form is None else spec_name(form)
        self._once, self._record = once, record
        self._pacing = {} if calls is None else calls.params.default_kw()
        self._places = asyncio.Semaphore(_ANY)
        self._starts = 0.0  # when the next call may start
        self._instruction: Instruction | None = None  # until it is on the Branch
        self._made: list[tuple[int, ActionRequestModel, ActionResponseModel | None]] = []
        self._reply, self._cut = "", False
        self._message: AssistantResponse | None = None
        self._value: BaseModel | None = None
        # only the turns bound it, whatever they hold
        bounds = {"max_turns": turns, "max_idle": turns, "max_refusals": turns + 1}
        tools = _offered(branch, calls.tools) if calls else []
        super().__init__(branch, _Unread(), tools, model, options, bounds, shown)

    def answer(self) -> Answer:
        made = sorted(self._made, key=itemgetter(0))
        return Answer(
            value=self._value,
            text=self._reply,
            message=self._message,
            calls=[(asked, response) for _, asked, response in made],
            why="" if self._over() else self._why(),
            unfit=self._run.unfit,
            cut=self._cut,
        )

    def _over(self) -> bool:
        if self._form is None:
            return isinstance(self._run.outcome, Success | Stopped)
        return self._value is not None

    def _why(self) -> str:
        if self._cut:
            return _CUT
        if self._run.retry_error is not None:
            return self._run.retry_error
        return "the reply holds no answer" if self._reply.strip() else "the reply has no text"

    # the run

    def _effect(self, tool: Tool) -> str:
        return "read"  # the calls of a turn start together, and `_places` holds those that may not

    async def _opening(self, admission: Admission, instruction: Instruction) -> Prepared:
        self._instruction = instruction
        return await opening(
            self._branch,
            admission,
            instruction,
            self._notices,
            model=self._model,
            progression=self._shown,
            record=self._record,
        )

    def _ends(self) -> dict[str, Any]:
        if self._form is None:
            return {"answer": True}
        return {"emits": (self._form,), "accept": self._accept, "read": self._read}

    def _ended(self, run: Run) -> None:
        if isinstance(run.outcome, Exhausted) and run.outcome.reason == "context":
            raise InputTokenCapError(
                f"the model was not asked again: the conversation is ~{run.context_figure} tokens, over the "
                f"{run.bounds['context_budget']} it may hold",
                details={"reason": "context", "turns": run.turn},
            )

    def _stop(self) -> bool:
        if super()._stop():
            return True
        run = self._run
        if run.turn == 1:
            return False
        if self._form is None:
            return bool(self._made)
        # a turn that called tools or kept values is on its way to an answer
        astray = run.retry_error is not None or run.idle_turns > 0
        return astray and (self._cut or (self._once and not run.refusals))

    def _read(self, text: str) -> dict[str, Any] | None:
        value = None if self._reader is None else self._reader(text)
        return None if value is None else {self._name: value}

    async def _accept(self, run: Run, fields: dict[str, Any]) -> None:
        """The answer is taken once every call has ended, also one it does not point at."""
        if waited := [task for task in run.tasks if not task.done()]:
            await asyncio.wait(waited)
        value = fields.get(self._name)
        # an output that needs no field may be left out of OUT{}
        self._value = self._form.model_validate({}) if value is None else value
        kept_as(self._message, self._value, self._reply)

    # a turn

    async def _ask(self, call: Callable[[], Any]) -> Any:
        self._run.unfit = None  # it is said of the last turn alone
        self._places = asyncio.Semaphore(self._at_once())  # a command-line agent calls in its turn
        reply = await super()._ask(call)
        self._reply, self._cut = str(reply), getattr(reply, "limited", False) is True
        self._places = asyncio.Semaphore(self._at_once(self._reply))
        return reply

    def _keep(self, answer: AssistantResponse) -> None:
        self._message = answer
        if self._record:
            self._begin()
            super()._keep(answer)

    def _begin(self) -> None:
        """The instruction is on the Branch once something follows it, so a request that fails leaves none."""
        if self._instruction is not None:
            self._branch.msgs.add(self._instruction)
            self._instruction = None

    # its calls

    def _checks(self) -> bool:
        return not self._how.run  # the program is given the calls, and nothing else checks them

    def _at_once(self, reply: str = "") -> int:
        if self._how is None or self._how.in_order:
            return 1
        info = None if self._form is None else self._form.model_fields.get("action_strategy")
        if reply and info is not None:
            keys = {"action_strategy", info.alias, info.validation_alias}
            if _says_in_order(reply, self._name, keys):
                return 1
        return self._pacing.get("max_concurrent") or _ANY

    async def _call(self, tool: Tool, request: Any, _: Any) -> Any:
        place = next(self._asked)
        asked = ActionRequestModel(function=tool.function, arguments=request.root)
        if not self._how.run:
            self._made.append((place, asked, None))
            return _KEPT
        if self._error is not None:
            raise ToolError("the run ended before this call was made")
        try:
            answer, response = await self._make(place, tool, asked)
        except Exception as e:
            self._error = self._error or e
            self._run.interrupt()
            raise
        self._made.append((place, asked, response))
        if answer is None:
            raise ToolError("it did not end in the time it had")
        call = called(answer)
        self._calls.append((place, call))
        if call.error is not None:
            raise ToolError(call.error)
        return call.result

    async def _make(
        self, place: int, tool: Tool, asked: ActionRequestModel
    ) -> tuple[ActionResponse | None, ActionResponseModel | None]:
        """One call under the program's `call_params`. The message is None for one that they gave another result."""
        branch, how, stopped = self._branch, self._how, []
        self._begin()
        message = ActionRequest(
            content={"function": asked.function, "arguments": asked.arguments},
            sender=branch.id,
            recipient=tool.id,
        )

        begun = False

        async def one(_: Any) -> Any:
            nonlocal begun
            begun = True
            return await _act(branch, message, how.suppress_errors, how.verbose, stopped=stopped)

        await self._turn_to_start()
        async with self._places:
            try:
                found = await how.params([0], one, max_concurrent=None, throttle_period=None)
            except asyncio.CancelledError:
                if begun:
                    self._calls.append((place, called(_cut_off(branch, message))))
                raise
        if stopped:
            raise stopped[0]
        uid = message.content.action_response_id
        return (None if uid is None else branch.msgs.get(uid)), (found[0] if found else None)

    async def _turn_to_start(self) -> None:
        if period := self._pacing.get("throttle_period"):
            now = time.monotonic()
            start = max(now, self._starts)
            self._starts = start + period
            await asyncio.sleep(start - now)

    async def _refusals(self) -> None:
        while self._unmade:
            name, arguments, why = self._unmade.pop(0)
            place = next(self._asked)
            if self._how is not None and self._how.run:
                given = {"function": name, "arguments": arguments}
                response = ActionResponseModel(**given, output={"error": why})
                self._made.append((place, ActionRequestModel(**given), response))
            if self._record:
                self._begin()
                answer = _refused(self._branch, name, arguments, why)
                self._calls.append((place, called(answer)))


def _says_in_order(reply: str, name: str, keys: set[Any]) -> bool:
    """Whether a turn asks for its own calls to be made one after the other, in the `action_strategy` of its
    answer, under one of its `keys`."""
    try:
        program = lndl.parse(reply)
    except lndl.LNDLError:
        return False
    said = [var.value for var in program.lvars if var.field in keys]
    out = None if program.out is None else program.out.fields.get(name)
    if isinstance(out, dict):
        said += [value for key, value in out.items() if key in keys]
    return any(isinstance(s, str) and s.strip(" \"'\n") == "sequential" for s in said)
