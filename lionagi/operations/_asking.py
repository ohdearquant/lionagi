# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""What `operate`, `communicate` and `parse` share: an answer in a form, asked for in one run (ADR-0163 D5)."""

import logging
from collections.abc import Callable, Mapping
from dataclasses import replace
from functools import partial
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, JsonValue

from lionagi.ln import AlcallParams, extract_json, is_pydantic_model_class, to_list
from lionagi.runtime.spec import spec_name

from ._answer import filled, form_class, keyed_class
from ._defaults import get_default_parse_call
from ._matching import read_fields
from .schema.json_structure import JsonStructure
from .types import (
    ChatParam,
    ExtractionError,
    ParseError,
    ParseParam,
    SchemaRejectedError,
    UnparsedResponse,
)

if TYPE_CHECKING:
    from lionagi.conversation import Branch
    from lionagi.conversation._answering import Answer, Calls
    from lionagi.protocols.messages import Instruction

__all__ = ("ask", "form_of", "parse_error", "reader", "turns_of", "unparsed")

logger = logging.getLogger(__name__)

_CALLS = ("action_requests", "action_required")
_NO_CALL = (
    "no tool was called: a call is a command, such as <lact c1>name(argument=value)</lact>, and no field of the "
    "answer"
)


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
    parse_param: ParseParam | None,
    structure: JsonStructure | None = None,
    *,
    commands: bool = False,
) -> Callable[[str], Any]:
    """What finds the answer in a text that is not in the command language. It gives None for a text without JSON,
    and a `ValueError` says what is wrong with one that has it. A `structure` reads its own way. With `commands` a
    call written as a field of the answer, as 1.x asked for it, is an error that says how one is made."""
    params = None if parse_param is None else parse_param.fuzzy_match_params
    if structure is not None:
        return partial(structure.parse, fuzzy_match_params=params)
    keys = None if parse_param is None else parse_param.response_format
    if not isinstance(keys, Mapping):
        keys = form
        if any(info.validation_alias for info in form.model_fields.values()):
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


def turns_of(parse_param: ParseParam) -> int:
    """The first turn, and one for each time an answer that does not fit may be asked for again."""
    call = parse_param.alcall_params
    if isinstance(call, dict):
        call = AlcallParams(**call)
    call = get_default_parse_call() if parse_param._is_sentinel(call) else call
    return (call.retry_attempts or 0) + 1


async def ask(
    branch: "Branch",
    instruction: "JsonValue | Instruction",
    chat_param: ChatParam,
    parse_param: ParseParam | None,
    form: type[BaseModel] | None,
    *,
    calls: "Calls | None" = None,
    turns: int = 5,
) -> "Answer":
    """The answer to `instruction` in `form`. A model given to parse with is asked in place of a second turn."""
    from lionagi.conversation._answering import answer_in, kept_as

    from .parse.parse import parse

    asked, given = branch._request(instruction, chat_param, form=False)
    other = None if parse_param is None else parse_param.imodel
    if ParseParam._is_sentinel(other) or other is given["model"] or form is None:
        other = None
    way = chat_param.structure
    own = form is not None and isinstance(way, type) and way is not JsonStructure
    answer = await answer_in(
        form,
        branch,
        asked,
        read=None
        if form is None
        else reader(form, parse_param, way(form) if own else None, commands=calls is not None),
        calls=calls,
        turns=turns,
        once=other is not None,
        **given,
    )
    if other is None or answer.value is not None or answer.cut:
        return answer
    value = await parse(
        branch, answer.text, parse_param.with_updates(handle_validation="return_value")
    )
    if isinstance(value, UnparsedResponse):
        return replace(answer, why=value.reason or answer.why, unfit=value.validation_error)
    if not isinstance(value, form):
        value = form.model_validate(value if isinstance(value, dict) else value.__dict__)
    kept_as(answer.message, value, answer.text)
    return replace(answer, value=value, why="", unfit=None)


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


def parse_error(message: str, unfit: Any) -> ParseError:
    made = ExtractionError if unfit is None else SchemaRejectedError
    return made(message, validation_error=unfit)
