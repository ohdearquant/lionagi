# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

import warnings
from typing import TYPE_CHECKING, Any, Literal

from pydantic import JsonValue

from lionagi.ln import fuzzy_validate_mapping
from lionagi.ln.types import Undefined

from .._asking import ask, form_of, parse_error, turns_of, unparsed
from .._defaults import STANDARD_REMOVED_KWARGS, make_parse_param
from ..types import ChatParam, ParseParam

if TYPE_CHECKING:
    from lionagi.conversation import Branch
    from lionagi.protocols.messages.instruction import Instruction


def prepare_communicate_kw(
    branch: "Branch",
    instruction=None,
    *,
    guidance=None,
    context=None,
    plain_content=None,
    sender=None,
    recipient=None,
    progression=None,
    response_format=None,
    request_fields=None,
    chat_model=None,
    parse_model=None,
    skip_validation=False,
    images=None,
    image_detail: Literal["low", "high", "auto"] = "auto",
    num_parse_retries=3,
    fuzzy_match_kwargs=None,
    clear_messages=False,
    **kwargs,
):
    from .._guards import reject_removed_kwargs

    reject_removed_kwargs(kwargs, STANDARD_REMOVED_KWARGS, where="communicate")

    imodel = chat_model or branch.chat_model
    if parse_model is None:
        # a parse model of the Branch's own reads the answers of any model
        own = branch.parse_model is not branch.chat_model
        parse_model = branch.parse_model if own else imodel

    if num_parse_retries > 5:
        warnings.warn(
            f"num_parse_retries={num_parse_retries} is high. Lowering to 5. Suggestion: <3",
            UserWarning,
            stacklevel=2,
        )
        num_parse_retries = 5

    chat_param = ChatParam(
        guidance=guidance,
        context=context,
        sender=sender or branch.user or "user",
        recipient=recipient or branch.id,
        response_format=response_format,
        progression=progression,
        tool_schemas=[],
        images=images or [],
        image_detail=image_detail,
        plain_content=plain_content or "",
        imodel=imodel,
        imodel_kw=kwargs,
    )

    parse_param = None
    if response_format and not skip_validation:
        fuzzy_kw = fuzzy_match_kwargs or {}
        handle_validation = fuzzy_kw.pop("handle_validation", "raise")

        parse_param = make_parse_param(
            response_format,
            parse_model,
            handle_validation=handle_validation,
            num_retries=num_parse_retries,
            fuzzy_kw=fuzzy_kw,
        )

    return {
        "instruction": instruction or "",
        "chat_param": chat_param,
        "parse_param": parse_param,
        "clear_messages": clear_messages,
        "skip_validation": skip_validation,
        "request_fields": request_fields,
    }


async def communicate(
    branch: "Branch",
    instruction: "JsonValue | Instruction",
    chat_param: ChatParam,
    parse_param: ParseParam | None = None,
    clear_messages: bool = False,
    skip_validation: bool = False,
    request_fields: dict | None = None,
) -> Any:
    if clear_messages:
        branch.msgs.clear()

    if parse_param and chat_param.response_format and not skip_validation:
        return await _in_form(branch, instruction, chat_param, parse_param)

    _, res = await branch._turn(instruction, chat_param, record=True)

    if skip_validation:
        return res.response

    if request_fields is not None:
        _d = fuzzy_validate_mapping(
            res.response,
            request_fields,
            handle_unmatched="force",
            fill_value=Undefined,
        )
        return {k: v for k, v in _d.items() if v != Undefined}

    return res.response


async def _in_form(
    branch: "Branch",
    instruction: "JsonValue | Instruction",
    chat_param: ChatParam,
    parse_param: ParseParam,
) -> Any:
    form, made = form_of(chat_param.response_format)
    turns = turns_of(parse_param) + 1  # the answer, and what `parse` would ask to repair it
    answer = await ask(branch, instruction, chat_param, parse_param, form, turns=turns)
    if answer.value is not None:
        return made(answer.value)
    match parse_param.handle_validation:
        case "raise":
            error = parse_error(f"Failed to parse response: {answer.why}", answer.unfit)
            raise ValueError(
                f"Failed to parse model response into {chat_param.response_format}: {error}"
            ) from error
        case "return_none":
            return None
        case _:
            return unparsed(answer.text, answer.why, answer.unfit, chat_param.response_format)
