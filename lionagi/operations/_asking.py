# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""What the operations share: a request to a model, and an answer in a form, asked for in one run (ADR-0163 D5)."""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, ValidationError

from lionagi._errors import InputTokenCapError, RequestRefusedError
from lionagi.conversation._chat import chat
from lionagi.conversation._messages import _instruction_of
from lionagi.ln import extract_json, is_pydantic_model_class, to_list
from lionagi.runtime.spec import spec_name

from ._answering import Answer, Calls, answer_in, kept_as
from ._forms import filled, form_class, keyed_class
from ._matching import in_form, read_fields
from ._unrecorded import unrecorded
from .types import UnparsedResponse

if TYPE_CHECKING:
    from lionagi.conversation import Branch
    from lionagi.ln.fuzzy import FuzzyMatchKeysParams
    from lionagi.protocols.messages import Instruction

__all__ = ("Request", "ask", "form_of", "parsed", "reader", "request_of", "turn", "unparsed")

logger = logging.getLogger(__name__)

_CALLS = ("action_requests", "action_required")
_NO_CALL = (
    "no tool was called: a call is a command, such as <lact c1>name(argument=value)</lact>, and no field of the "
    "answer"
)
_READ_THIS = (
    "Put what the text in the context says into the output. Add nothing that it does not say."
)
_WHY_CHARS = (
    800  # a validation error lists every field that is wrong; the rest of it is not shown a model
)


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


def form_of(response_format: Any) -> tuple[type[BaseModel], Callable[[BaseModel], Any]]:
    """The class a model is asked for, and what makes the program's own value of an answer in it: an instance of the
    class it gave, or a dict with the keys it gave."""
    if isinstance(response_format, BaseModel):
        response_format = type(response_format)
    if not is_pydantic_model_class(response_format):
        return keyed_class(response_format)
    form = form_class(response_format.__name__, response_format)
    if form is response_format:
        return form, lambda value: value
    return form, lambda value: filled(response_format, value)


def reader(
    form: type[BaseModel],
    wanted: Any = None,
    params: FuzzyMatchKeysParams | dict | None = None,
    *,
    commands: bool = False,
) -> Callable[[str], Any]:
    """What finds the answer in a text that is not in the command language. It gives None for a text without JSON,
    and a `ValueError` says what is wrong with one that has it. The keys of the JSON are matched to those of `wanted`
    when that is a dict, and else to the fields of the form, as `params` say. With `commands` a call written as a field
    of the answer, as 1.x asked for it, is an error that says how one is made."""
    keys = wanted if isinstance(wanted, Mapping) else form
    if keys is form and any(info.validation_alias for info in form.model_fields.values()):
        params = None  # the class reads other keys than the names of its fields
    said = spec_name(form)

    def read(text: str) -> Any:
        found = extract_json(text, fuzzy_parse=True, return_one_if_single=False)
        if not found:
            return None
        found = to_list(found, flatten=True)[0]
        # some models name the output around its fields
        if isinstance(found, dict) and found.keys() == {said} and said not in form.model_fields:
            found = found[said]
        if commands and isinstance(found, dict):
            calls = [found.pop(name, None) for name in _CALLS if name not in form.model_fields]
            if any(calls):
                raise ValueError(_NO_CALL)
        return read_fields(found, keys, params)

    return read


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
        asked.content = asked.content.with_updates(response_format=None, structure=None)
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


def unparsed(text: str, why: str, unfit: Any, response_format: Any) -> UnparsedResponse:
    """The text a model wrote last, with why it is no answer."""
    if unfit is not None:
        logger.warning(
            "the response was read but did not satisfy %s; returning its text. Validation error: %s",
            getattr(response_format, "__name__", response_format),
            why,
        )
    kind = "extraction" if unfit is None else "validation"
    return UnparsedResponse(text, failure_kind=kind, validation_error=unfit, reason=why)


def _said(error: Exception) -> str:
    said = str(error).strip() or type(error).__name__
    return said if len(said) <= _WHY_CHARS else said[:_WHY_CHARS] + " …(truncated)"
