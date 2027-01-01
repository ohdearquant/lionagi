"""What a chat shows its model, compiled from the Branch's messages (ADR-0158 D3).

The text is the one lionagi 1.x sends for the same call (D2): a tool's result goes into the context of the
instruction after it, answers side by side are one answer, of instructions side by side the first is
shown, and the system text and the context providers' blocks open the first instruction. A run in which the
model acts is shown each result by itself, as it is shown those of its own calls. Nothing stored
is changed: a message the compile has to change is a copy, and any other is rendered again only when what is
shown of it changed.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from lionagi._errors import EmptyOutgoingContentError
from lionagi.libs.schema.minimal_yaml import minimal_yaml
from lionagi.protocols.messages import (
    ActionResponse,
    AssistantResponse,
    AssistantResponseContent,
    Instruction,
    InstructionContent,
)
from lionagi.protocols.messages._context import _carries_context, _shown_once, _without_context
from lionagi.protocols.messages._result_render import _ResultItem, _shortened, _ToolResultTail
from lionagi.protocols.messages.message import Message, MessageContent, _rendered_once
from lionagi.runtime.actor import Result, captured
from lionagi.runtime.checkpoint import row_json
from lionagi.runtime.record import Image

from ._turns import called

__all__ = ("Compiled", "Turn", "compile_chat")

# An instruction already answered asks for no format and offers no tool any more
_PAST: dict[str, Any] = {"tool_schemas": [], "response_format": None}
_ARGUMENT = 80  # the most characters shown of one argument of an earlier call


@dataclass(frozen=True, slots=True)
class Turn:
    """One message of the request, or the result of one tool, and the ids of the Branch's messages it was
    compiled from."""

    role: Literal["user", "assistant", "tool"]
    content: str | tuple[str | Image, ...] | Result
    messages: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Compiled:
    """The conversation before the current instruction, and what the current instruction asks. `inputs`
    is empty when that instruction renders nothing and carried nothing to render."""

    history: tuple[Turn, ...]
    inputs: tuple[Turn, ...]


class _Entry:
    """A stored message as it stands, or a copy of its content once the compile has changed it."""

    __slots__ = ("_copy", "_ids", "_source")

    def __init__(self, source: Message, *, copy: MessageContent | None = None) -> None:
        self._source = source
        self._copy = copy
        self._ids: tuple[str, ...] | None = None

    @property
    def ids(self) -> tuple[str, ...]:
        return (str(self._source.id),) if self._ids is None else self._ids

    @ids.setter
    def ids(self, ids: tuple[str, ...]) -> None:
        self._ids = ids

    @property
    def content(self) -> Any:
        return self._source.content if self._copy is None else self._copy

    @property
    def answered(self) -> bool:
        return isinstance(self.content, AssistantResponseContent)

    def change(self, **updates: Any) -> Any:
        if self._copy is None:
            self._copy = _as_history(self._source.content, updates)
        else:
            self._copy = self._copy.with_updates(**updates)
        return self._copy

    def turn(self) -> Turn | None:
        """What it is in the request, None when it says nothing. A stored message as it stands keeps its
        turn for the next request until what is shown of it changes. The id is part of that: a shallow copy
        of a message shares what is kept."""
        if self._copy is not None:
            return self._turn()
        content = self._source.content
        past = _PAST if isinstance(content, InstructionContent) else ()
        shown = [getattr(content, name) for name in content.field_names() if name not in past]
        shown += str(self._source.id), type(content).__qualname__
        return _rendered_once(self._source, "turn", shown, self._turn)

    def _turn(self) -> Turn | None:
        content = self._copy
        if content is None:
            content = _as_history(self._source.content, {})
        rendered = content.rendered
        # whitespace alone says nothing, and some providers refuse a whole request for an empty text
        if not (rendered.strip() if isinstance(rendered, str) else rendered):
            return None
        return Turn("assistant" if self.answered else "user", _parts(rendered), self.ids)


def _as_history(content: Any, updates: dict[str, Any]) -> Any:
    if isinstance(content, InstructionContent):
        updates = {**_PAST, **updates}
    return content.with_updates(**updates) if updates else content


def _with_results(entry: _Entry, results: list[ActionResponse], limit: int | None) -> None:
    """Puts the results that came before an instruction into its context, each value once."""
    content = entry.content
    context = content.prompt_context
    held, added = list(context), []
    for message in dict.fromkeys(results):
        item = _ResultItem.collect(message, limit)
        if item.value not in held:
            held.append(item.value)
            added.append(item)
    if added and type(content) is InstructionContent and not content.plain_content:
        held = [*context, _ToolResultTail(added)]  # each rendered once, on its own message
    entry.change(prompt_context=held)
    entry.ids = (*(str(message.id) for message in results), *entry.ids)


def _result(message: ActionResponse, limit: int | None) -> Turn:
    """A result by itself, under the call it is of: the words the model called in are not shown again."""
    call = called(message)
    given = []
    for name, value in call.arguments.items():
        text = row_json(value, ensure_ascii=False)
        given.append(f"{name}={text if len(text) <= _ARGUMENT else text[: _ARGUMENT - 1] + '…'}")
    value = captured(call.result if limit is None else _shortened(call.result, limit))
    of = f"{call.name}({', '.join(given)})"
    return Turn("tool", Result(of, call.error is None, value, call.error), (str(message.id),))


def _guidance(content: InstructionContent) -> str:
    value = content.guidance or ""
    return value if isinstance(value, str) else minimal_yaml(value).strip()


def _parts(rendered: str | list[dict[str, Any]]) -> str | tuple[str | Image, ...]:
    if isinstance(rendered, str):
        return rendered
    return tuple(
        part["text"]
        if part["type"] == "text"
        else Image(part["image_url"]["url"], part["image_url"]["detail"] or "auto")
        for part in rendered
    )


def compile_chat(
    branch: Any,
    instruction: Instruction,
    *,
    progression: Iterable[Any] | None = None,
    blocks: Sequence[str] = (),
    model: Any = None,
    apart: bool = False,
) -> Compiled:
    """The messages of `progression`, which may be none, or else of the Branch's own view, then `instruction`.

    The system message is shown at the head of the first instruction. When that one has `plain_content`,
    which is shown as it is and in place of everything else the instruction holds, the model does not see
    the system message, as in 1.x.

    `blocks` are what the context providers gathered for this call. They are shown before the guidance, or
    before the plain content of an instruction that has it. `model` says how much of a tool's
    result it is shown (`tool_result_max_chars`). `apart` leaves each result where it is in the conversation,
    as a turn of its own. When one comes before every instruction, the system message is a turn before it.
    """
    limit = getattr(model, "tool_result_max_chars", None)
    stored, system = branch.msgs, branch.msgs.system
    entries: list[_Entry | Turn] = []
    results: list[ActionResponse] = []
    asked = False  # whether the message before is an instruction, itself shown or not
    once, shown = _shown_once(), False  # what a loop shows in the first instruction that has it
    for uid in branch.progression if progression is None else progression:
        message = stored.get(uid)
        if isinstance(message, ActionResponse):
            if apart:
                entries.append(_result(message, limit))
                asked = False
            else:
                results.append(message)
        elif isinstance(message, AssistantResponse):
            if message.metadata.get("says_nothing"):
                pass  # a turn of an acting run that held calls alone
            elif entries and isinstance(last := entries[-1], _Entry) and last.answered:
                said = (last.content.assistant_response, message.content.assistant_response)
                last.change(assistant_response="\n\n".join(said))
                last.ids = (*last.ids, str(message.id))
            else:
                entries.append(_Entry(message))
            asked = False
        elif isinstance(message, Instruction):
            if not asked:
                entry = _Entry(message)
                if once and _carries_context(message, once):
                    if shown:
                        entry.change(prompt_context=_without_context(message, once))
                    shown = True
                if results:
                    _with_results(entry, results, limit)
                entries.append(entry)
            results, asked = [], True

    current = _Entry(instruction, copy=instruction.content)
    if shown and _carries_context(instruction, once):
        current.change(prompt_context=_without_context(instruction, once))
    if results:
        _with_results(current, results, limit)
    entries.append(current)

    block = "\n".join(blocks)
    if system is not None and isinstance(entries[0], Turn):  # no result is read before it
        if text := system.rendered.strip():
            entries.insert(0, Turn("user", text, (str(system.id),)))
    elif system is not None:
        head = entries[0]
        if not isinstance(head.content, InstructionContent):
            raise ValueError("First message in progression must be an Instruction or System")
        text, guidance = system.rendered, _guidance(head.content)
        opening = "\n\n".join(p for p in (text, block, guidance) if p) if block else text + guidance
        head.change(guidance=opening)
        head.ids = (str(system.id), *head.ids)
        if not head.content.plain_content:  # plain content is shown in place of the guidance
            block = ""

    turns: list[Turn] = []
    before_current = 0
    for entry in entries:
        if isinstance(entry, Turn):
            turns.append(entry)
            continue
        turn = entry.turn()
        if entry is current:
            before_current = len(turns)
            if turn is None:
                _check_nothing_asked(instruction.content)
        if turn is None:
            continue
        if block and isinstance(content := entry.content, InstructionContent):
            if content.plain_content:
                entry.change(plain_content=f"{block}\n{content.plain_content}")
            else:
                guidance = _guidance(content)
                entry.change(guidance=f"{block}\n{guidance}" if guidance else block)
            turn, block = entry.turn(), ""
        turns.append(turn)
    return Compiled(tuple(turns[:before_current]), tuple(turns[before_current:]))


def _check_nothing_asked(content: InstructionContent) -> None:
    """An instruction that renders nothing is left out only when it asked nothing: a request that lost
    what the caller wrote is not sent."""
    if content.instruction or content.plain_content or content.images:
        raise EmptyOutgoingContentError(
            "Refusing to call the model: the current instruction rendered empty, though it holds "
            f"content (instruction_len={len(content.instruction or '')}, "
            f"plain_content_len={len(content.plain_content or '')}, "
            f"has_images={bool(content.images)}). It was lost while the request was assembled."
        )
