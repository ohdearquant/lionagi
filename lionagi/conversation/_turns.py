"""What a program hears of a conversation as it grows: each finished turn, once (ADR-0159 D6), and on the bus each
call of a model (ADR-0161 D2)."""

from __future__ import annotations

import asyncio
import inspect
import re
import time
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Literal

from lionagi.protocols.messages import (
    ActionRequest,
    ActionResponse,
    ActionResponseContent,
    AssistantResponse,
    Instruction,
)
from lionagi.runtime.checkpoint import row_json

if TYPE_CHECKING:
    from ._chat import Admission
    from .branch import Branch

__all__ = (
    "Notices",
    "ToolCall",
    "Turn",
    "answered",
    "asked",
    "called",
    "over",
    "requested",
    "tell",
    "turn_of",
    "words",
)


@dataclass(frozen=True, slots=True, kw_only=True)
class ToolCall:
    """A tool the model called in its turn: its `result`, or the `error` when it failed or was not called."""

    name: str
    arguments: dict[str, Any]
    result: Any = None
    error: str | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class Turn:
    """One finished turn of a conversation a Branch records, as `Branch(on_turn=...)` is given it.

    `text` is what was asked, in the caller's own words, or the answer as the Branch keeps it. `message` is the
    message it keeps, which has the guidance, the context and the images too. `run` is the id of the run the
    turn is part of, and `ended` when it was over, in seconds since the epoch. The rest is of a model's turn:
    the `calls` it made, the `model`'s name, the `usage` as the provider reported it and the `cost` in US
    dollars, each None when nobody said. An operation that asks its model more than once has a turn for each.
    """

    role: Literal["user", "assistant"]
    text: str
    run: str
    ended: float
    message: Instruction | AssistantResponse
    calls: tuple[ToolCall, ...] = ()
    model: str | None = None
    usage: dict[str, Any] | None = None
    cost: float | None = None


def words(asked: Any) -> str:
    """What was asked, as text. A value that is not text is written as JSON."""
    if isinstance(asked, Instruction):
        asked = asked.content.plain_content or asked.content.instruction
    if asked is None:
        return ""
    return asked if isinstance(asked, str) else row_json(asked, ensure_ascii=False)


def requested(calls: Any) -> list[dict[str, Any]]:
    """The tool calls a program asks for, by name and arguments."""
    names = ("function", "arguments")
    return [
        {
            name: call.get(name) if isinstance(call, dict) else getattr(call, name, None)
            for name in names
        }
        for call in (calls if isinstance(calls, list) else [calls])
    ]


async def asked(branch: Branch, admission: Admission, instruction: Instruction) -> None:
    """Tells of the user's turn, before the model is asked."""
    if branch._on_turn is None:
        return
    await over(branch, admission)  # the model's turn before it has all its results by now
    await tell(
        branch,
        Turn(
            role="user",
            text=words(instruction),
            run=admission.run,
            ended=time.time(),
            message=instruction,
        ),
    )


def answered(branch: Branch, admission: Admission, answer: AssistantResponse, model: Any) -> None:
    """Keeps the model's turn to be told of once it is over: an operation may still run what it calls."""
    if branch._on_turn is not None:
        admission.answered.append(turn_of(answer, admission.run, model))


def turn_of(answer: AssistantResponse, run: str, model: Any) -> Turn:
    """The model's turn that `answer` keeps, without the calls it made."""
    said = answer.metadata["model_response"]
    return Turn(
        role="assistant",
        text=answer.response,
        run=run,
        ended=time.time(),
        message=answer,
        model=said.get("model") or getattr(model, "model", None),
        usage=said.get("usage"),
        cost=said.get("total_cost_usd"),
    )


async def over(branch: Branch, admission: Admission) -> None:
    """Tells of the model's turns that are kept, each with the calls it made."""
    while admission.answered:
        turn = admission.answered.popleft()
        # as it is by now: an operation may have had the answer written again
        text, calls = turn.message.response, _calls(branch, turn.message)
        await tell(branch, replace(turn, text=text, calls=calls))


def _calls(branch: Branch, answer: AssistantResponse) -> tuple[ToolCall, ...]:
    """The results on the Branch between `answer` and the turn after it. There are none when the answer is
    no longer there."""
    found: list[ToolCall] = []
    for message in reversed(branch.msgs.messages):
        if message.id == answer.id:
            return tuple(reversed(found))
        if isinstance(message, ActionResponse):
            found.append(called(message))
        elif not isinstance(message, ActionRequest):
            found.clear()
    return ()


def called(answer: ActionResponse) -> ToolCall:
    """The call that `answer` is the result of."""
    held = answer.content
    result, error = held.output, held.error
    if error is None and _failed(held):
        result, error = None, held.output["error"]
    return ToolCall(name=held.function, arguments=held.arguments, result=result, error=error)


def _failed(held: ActionResponseContent) -> bool:
    """Whether the output is what `operations.act` writes there for a call that failed or was not made."""
    said = held.output
    names = {"error", "function"}
    return (
        isinstance(said, dict)
        and said.keys() - {"arguments"} == names
        and said["function"] == held.function
    )


async def tell(branch: Branch, turn: Turn) -> None:
    """One at a time and in order. What the callback raises is raised here."""
    here = asyncio.current_task()
    if branch._hearing is here:
        raise RuntimeError(
            "on_turn recorded a turn on the Branch it hears of, and would hear of its own without end"
        )
    async with branch._telling:
        branch._hearing = here
        try:
            told = branch._on_turn(turn)
            if inspect.isawaitable(told):
                await told
        finally:
            branch._hearing = None


# --- on the bus of the actor

_IDENTIFIER = re.compile(r"[A-Za-z0-9_.:/-]{1,128}")
# a key set in the place of a model or a provider has an identifier's shape too
_CREDENTIAL = re.compile(
    r"(?i)(?:bearer[\s_-]|basic[\s_-]|sk-|sk_|pk-|pk_|rk_|ak_|api[_-]?key|"
    r"token[_-]|secret[_-]|ghp_|gho_|ghs_|ghr_|github_pat_|xox[baprs]-|gsk_|hf_|aiza|akia)"
)


class Notices:
    """The two events of one chat, `model.asked` and `model.answered`. The one after the call follows the one before it whatever happened between,
    and is not told when that one was not. A field holds a name, a count or an error's class, and never a text a
    provider sent: subscribers write these down."""

    def __init__(self, branch: Branch, model: Any) -> None:
        self._branch = branch
        self._model = getattr(model, "model", None) or ""
        self._provider = getattr(model, "provider", None) or ""
        self._open = False

    def before(self) -> None:
        """Told once until the call it is before is over."""
        if self._open:
            return
        self._open = True
        self._branch.actor.bus.emit("model.asked", **self._names())

    def after(
        self,
        status: Literal["completed", "failed", "error"],
        *,
        error: BaseException | None = None,
        latency_ms: float | None = None,
        tokens: dict[str, int] | None = None,
    ) -> None:
        if self._open:
            self._open = False
            self._branch.actor.bus.emit(
                "model.answered",
                **self._names(),
                status=status,
                latency_ms=latency_ms,
                tokens=tokens,
                error=None if error is None else type(error).__name__,
            )

    def _names(self) -> dict[str, str]:
        return {"model": _identifier(self._model), "provider": _identifier(self._provider)}


def _identifier(value: Any) -> str:
    named = isinstance(value, str) and _IDENTIFIER.fullmatch(value) and not _CREDENTIAL.match(value)
    return value if named else "unknown"
