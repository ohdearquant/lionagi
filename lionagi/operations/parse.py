# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Literal

from ._asking import no_answer, parsed
from ._forms import matching
from ._guards import refuse_form
from .types import (
    ExtractionError,
    HandleValidation,
    ParseError,
    SchemaRejectedError,
    UnparsedResponse,
)

if TYPE_CHECKING:
    from pydantic import BaseModel

    from lionagi.conversation import Branch

__all__ = (
    "ExtractionError",
    "ParseError",
    "SchemaRejectedError",
    "UnparsedResponse",
    "parse",
)


async def parse(
    branch: Branch,
    text: str,
    handle_validation: HandleValidation = "return_value",
    max_retries: int = 3,
    request_type: type[BaseModel] | None = None,
    similarity_algo: str | None = None,
    similarity_threshold: float | None = None,
    fuzzy_match: bool = True,
    handle_unmatched: Literal["ignore", "raise", "remove", "fill", "force"] = "force",
    fill_value: Any = None,
    fill_mapping: dict[str, Any] | None = None,
    strict: bool = False,
    response_format: type[BaseModel] | BaseModel | dict[str, Any] | None = None,
) -> Any:
    """`Branch.parse`. When the text has no answer in the form, `handle_validation` decides: the error, None, or the
    text as an `UnparsedResponse` with the last reason, and pydantic's error if there was one."""
    refuse_form(response_format)  # before the `or`: an empty one is false
    wanted = response_format or request_type
    refuse_form(wanted)
    value, why, unfit = await parsed(
        branch,
        text,
        wanted,
        matching(
            similarity_algo=similarity_algo,
            similarity_threshold=similarity_threshold,
            handle_unmatched=handle_unmatched,
            fill_value=fill_value,
            fill_mapping=fill_mapping,
            strict=strict,
            fuzzy_match=fuzzy_match,
        ),
        model=branch.parse_model,
        turns=(3 if max_retries is None else max_retries) + 1,
    )
    return no_answer(text, why, unfit, wanted, handle_validation) if why else value
