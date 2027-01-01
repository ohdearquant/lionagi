"""A context that the later requests of one loop show once."""

from collections.abc import Sequence
from contextvars import ContextVar
from typing import Any

from .instruction import Instruction
from .message import _rendered_once

# ReAct's caller context while one of its later calls runs. That call's request shows the context once: the
# pass that renders the history leaves it out of every rendered instruction after the first one carrying it,
# the current turn included.
_react_context: ContextVar[list[Any] | None] = ContextVar("_react_context", default=None)


def _shown_once() -> list[str] | None:
    """The loop's context items as an instruction renders them, or None outside a loop. An item that cannot
    be rendered is safer shown twice than silently lost, so that is None too."""
    if not (context := _react_context.get()):
        return None
    try:
        return _render_context(context)
    except Exception:
        return None


def _render_context(context: Sequence[Any]) -> list[str]:
    """Each context item as an instruction renders it, an entry of its context list."""
    from lionagi.libs.schema.minimal_yaml import minimal_yaml

    return [minimal_yaml([value]) for value in context]


def _held_context(instruction: Instruction) -> list[str]:
    """The instruction's context items as it renders them now."""
    held = instruction.content.prompt_context
    return list(_rendered_once(instruction, "context", held, lambda: tuple(_render_context(held))))


def _carries_context(instruction: Instruction, shown: Sequence[str]) -> bool:
    """Whether the instruction, rendered now, shows every one of these rendered context items.

    An instruction renders the context it was sent with as a list, one entry per item,
    unless plain content replaces its rendering. Each item has to render as the same text
    as a different item the instruction holds, so ``True`` does not stand in for ``1``
    nor ``0.0`` for ``-0.0``, and a context that repeats an item is carried only by an
    instruction that holds it as often. A value that cannot be rendered answers no.
    """
    if instruction.content.plain_content:
        return False
    try:
        if len(instruction.content.prompt_context) < len(shown):
            return False
        held = _held_context(instruction)
        for text in shown:
            if text not in held:
                return False
            held.remove(text)
    except Exception:
        return False
    return True


def _without_context(instruction: Instruction, shown: Sequence[str]) -> list[Any]:
    """The instruction's context with the items rendered as ``shown`` left out, one held
    item per shown item; only for an instruction that carries them."""
    held = list(instruction.content.prompt_context)
    rendered = _held_context(instruction)
    for text in shown:
        k = rendered.index(text)
        del rendered[k], held[k]
    return held
