# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

import warnings
from typing import TYPE_CHECKING, Any, Literal

from pydantic import JsonValue

from lionagi.ln import fuzzy_validate_mapping
from lionagi.ln.types import Undefined

from .._defaults import STANDARD_REMOVED_KWARGS, make_parse_param
from ..types import ChatParam, ParseParam

if TYPE_CHECKING:
    from lionagi.protocols.messages.instruction import Instruction
    from lionagi.session.branch import Branch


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
    include_token_usage_to_model: bool = False,
    **kwargs,
):
    from .._guards import reject_removed_kwargs

    reject_removed_kwargs(kwargs, STANDARD_REMOVED_KWARGS, where="communicate")

    imodel = chat_model or branch.chat_model
    parse_model = parse_model or branch.parse_model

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
        include_token_usage_to_model=include_token_usage_to_model,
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
        branch.msgs.clear_messages()

    ins, res = await branch._turn(instruction, chat_param, record=True)

    if skip_validation:
        return res.response

    if parse_param and chat_param.response_format:
        from lionagi._errors import InputTokenCapError
        from lionagi.protocols.messages.assistant_response import AssistantResponse
        from lionagi.service._output_limit import read_output_limit_stop

        from ..parse.parse import _keep_repair_responses, _try_propagate_structure, parse

        ins_content = getattr(ins, "content", None)
        parse_param = _try_propagate_structure(ins_content, parse_param)

        repairs: list[Any] = []
        try:
            out, res2 = await parse(
                branch,
                res.response,
                parse_param,
                return_res_message=True,
                stopped_at_output_limit=res.metadata.get("stopped_at_output_limit", False)
                or read_output_limit_stop(res.model_response)[0],
                repair_responses=repairs,
            )
            if res2 and isinstance(res2, AssistantResponse):
                res.metadata["original_text"] = res.response
                res.metadata["original_model_response"] = res.model_response
                # model_response is read-only property - update metadata instead
                res.metadata["model_response"] = res2.model_response
                if repairs[:-1]:
                    # The last repair is the response just set; the earlier ones did not parse.
                    res.metadata["repair_model_responses"] = repairs[:-1]
                res.content.assistant_response = res2.response
                if "reply_evidence" in res2.metadata:
                    res.metadata["reply_evidence"] = res2.metadata["reply_evidence"]
                else:
                    res.metadata.pop("reply_evidence", None)
                if branch._persist_message_update is not None:
                    await branch._persist_message_update(res)
            else:
                await _keep_repair_responses(branch, res, repairs)
            return out
        except InputTokenCapError:
            await _keep_repair_responses(branch, res, repairs)
            raise
        except ValueError as e:
            await _keep_repair_responses(branch, res, repairs)
            raise ValueError(
                f"Failed to parse model response into {chat_param.response_format}: {e}"
            ) from e

    if request_fields is not None:
        _d = fuzzy_validate_mapping(
            res.response,
            request_fields,
            handle_unmatched="force",
            fill_value=Undefined,
        )
        return {k: v for k, v in _d.items() if v != Undefined}

    return res.response
