# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import warnings
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, Literal

from lionagi.conversation._models import named
from lionagi.ln import fuzzy_validate_mapping
from lionagi.ln.types import Undefined

from ._asking import ask, no_answer, request_of, turn
from ._forms import form_of, matching
from ._guards import refuse_form, refuse_removed

if TYPE_CHECKING:
    from pydantic import BaseModel, JsonValue

    from lionagi.conversation import Branch
    from lionagi.conversation._models import Model
    from lionagi.protocols.generic import ID
    from lionagi.protocols.messages import Instruction, SenderRecipient

__all__ = ("communicate",)


async def communicate(
    branch: Branch,
    instruction: Instruction | JsonValue = None,
    *,
    guidance: JsonValue = None,
    context: JsonValue = None,
    plain_content: str | None = None,
    sender: SenderRecipient | None = None,
    recipient: SenderRecipient | None = None,
    progression: ID.IDSeq | None = None,
    response_format: type[BaseModel] | BaseModel | None = None,
    request_fields: dict[str, Any] | list[str] | None = None,
    chat_model: Model | None = None,
    parse_model: Model | None = None,
    skip_validation: bool = False,
    images: list[Any] | None = None,
    image_detail: Literal["low", "high", "auto"] | None = None,
    num_parse_retries: int = 3,
    clear_messages: bool = False,
    options: Mapping[str, Any] | None = None,
) -> BaseModel | dict[str, Any] | str | None:
    """`Branch.communicate`. `options` are those of the request. A `fuzzy_match_kwargs` in them has the settings
    of a `FuzzyMatchKeysParams`, which match the keys of an answer to the fields of its form, and a
    `handle_validation`, for which `"raise"` is taken when it has none."""
    options = dict(options or {})
    refuse_removed("communicate", options)
    settings = dict(options.pop("fuzzy_match_kwargs", None) or {})
    otherwise = settings.pop("handle_validation", "raise")
    refuse_form(response_format, read=not skip_validation)
    model, parser = named(chat_model, made=True) or branch.chat_model, named(parse_model, made=True)
    if num_parse_retries > 5:
        warnings.warn(
            f"num_parse_retries={num_parse_retries} is high. Lowering to 5. Suggestion: <3",
            UserWarning,
            stacklevel=2,
        )
        num_parse_retries = 5
    formed = bool(response_format) and not skip_validation
    if clear_messages:
        branch.msgs.clear()
    request = request_of(
        branch,
        instruction or "",
        guidance=guidance,
        context=context,
        plain_content=plain_content,
        sender=sender,
        recipient=recipient,
        shown=progression,
        response_format=None if formed else response_format,
        images=images,
        image_detail=image_detail,
        model=model,
        options=options,
    )
    if not formed:
        said = await turn(branch, request)
        if skip_validation or request_fields is None:
            return said
        how = matching(**{"handle_unmatched": "force", **settings}).to_dict()
        found = fuzzy_validate_mapping(said, request_fields, **{"fill_value": Undefined, **how})
        return {key: value for key, value in found.items() if value != Undefined}

    if parser is None:  # a parse model of the Branch's own reads the answers of any model
        parser = branch.parse_model if branch.parse_model is not branch.chat_model else model
    form, made = form_of(response_format)
    answer = await ask(
        branch,
        request,
        form,
        wanted=response_format,
        params=matching(**settings),
        parser=parser,
        turns=num_parse_retries + 2,
    )
    if answer.value is not None:
        return made(answer.value)
    return no_answer(answer.text, answer.why, answer.unfit, response_format, otherwise)
