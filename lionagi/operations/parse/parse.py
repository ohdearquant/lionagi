# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel
from pydantic import ValidationError as PydanticValidationError

from lionagi._errors import InputTokenCapError, RequestRefusedError
from lionagi.ln import extract_json, is_pydantic_model_class, to_list
from lionagi.ln.fuzzy import FuzzyMatchKeysParams
from lionagi.operations.schema.json_structure import JsonStructure
from lionagi.protocols.messages import AssistantResponse

from .._asking import form_of, parse_error, reader, turns_of, unparsed
from .._defaults import get_default_parse_call as get_default_call
from .._guards import refuse_operable
from .._matching import read_fields
from ..types import (
    ExtractionError,
    HandleValidation,
    ParseError,
    ParseParam,
    SchemaRejectedError,
)

if TYPE_CHECKING:
    from lionagi.conversation import Branch


# Validation errors list every offending field; keep the tail out of the prompt.
_MAX_REPORTED_ERROR_CHARS = 800

_ASKED = "Put what the text in the context says into the output. Add nothing that it does not say."


def prepare_parse_kws(
    branch: "Branch",
    text: str,
    handle_validation: HandleValidation = "return_value",
    max_retries: int = 3,
    request_type: type[BaseModel] | None = None,
    similarity_algo="jaro_winkler",
    similarity_threshold: float = 0.85,
    fuzzy_match: bool = True,
    handle_unmatched: Literal["ignore", "raise", "remove", "fill", "force"] = "force",
    fill_value: Any = None,
    fill_mapping: dict[str, Any] | None = None,
    strict: bool = False,
    response_format=None,
    request_fields=None,
    structure=None,
    return_res_message: bool = False,
    **kw,
):
    refuse_operable(response_format)  # before the `or`: an empty one is false
    response_format = response_format or request_type
    _alcall_params = get_default_call()
    max_retries = max_retries or 3

    fuzzy_params = FuzzyMatchKeysParams(
        similarity_algo=similarity_algo,
        similarity_threshold=similarity_threshold,
        handle_unmatched=handle_unmatched,
        fill_value=fill_value,
        fill_mapping=fill_mapping,
        strict=strict,
        fuzzy_match=fuzzy_match,
    )

    return {
        "text": text,
        "parse_param": ParseParam(
            response_format=response_format or request_fields,
            structure=structure,
            fuzzy_match_params=fuzzy_params,
            handle_validation=handle_validation,
            alcall_params=_alcall_params.with_updates(retry_attempts=max_retries),
            imodel=branch.parse_model,
            imodel_kw=kw,
        ),
        "return_res_message": return_res_message,
    }


async def parse(
    branch: "Branch",
    text: str,
    parse_param: ParseParam,
    return_res_message: bool = False,
) -> Any | tuple[Any, AssistantResponse | None]:
    """What `text` holds in the form of `parse_param`. A model is asked for it only when the text does not have the
    form as it is. When that gives none either, `handle_validation` decides: the error, None, or the text as an
    `UnparsedResponse` with the last reason, and pydantic's error if there was one."""
    structure = parse_param.structure if isinstance(parse_param.structure, JsonStructure) else None
    wanted = parse_param.response_format if structure is None else structure.response_schema()
    fuzzy = parse_param.fuzzy_match_params
    try:
        if structure is not None:
            result = structure.parse(text, fuzzy_match_params=fuzzy)
        else:
            result = _validate_dict_or_model(text, wanted, fuzzy)
        return (result, None) if return_res_message else result
    except Exception as e:
        why, unfit = _said(e), getattr(e, "validation_error", None)

    if not str(text or "").strip():
        why, unfit = "the response has no text to parse", None
    else:
        try:
            value, message, why, unfit = await _asked_for(
                branch, text, why, parse_param.with_updates(response_format=wanted), structure
            )
            if message is not None:
                return (value, message) if return_res_message else value
        except (InputTokenCapError, RequestRefusedError):
            # max_input_tokens or a hook refused the request before it was sent. That is no parse failure, and
            # an unparsed text would let the caller go on as if it were.
            raise
        except Exception as e:
            from .._unrecorded import unrecorded

            if unrecorded(e):
                raise
            why, unfit = _said(e), getattr(e, "validation_error", None)

    match parse_param.handle_validation:
        case "raise":
            raise parse_error(f"Failed to parse response: {why}", unfit)
        case "return_none":
            return (None, None) if return_res_message else None
        case _:
            value = unparsed(text, why, unfit, parse_param.response_format)
            return (value, None) if return_res_message else value


def _said(error: Exception) -> str:
    said = str(error).strip() or type(error).__name__
    if len(said) > _MAX_REPORTED_ERROR_CHARS:
        said = said[:_MAX_REPORTED_ERROR_CHARS] + " …(truncated)"
    return said


async def _asked_for(
    branch: "Branch", text: str, why: str, param: ParseParam, structure: JsonStructure | None
) -> tuple[Any, AssistantResponse | None, str, Any]:
    """What a model makes of the text, with its message; or None twice, why there is none, and the validation error
    if that is why. No message is added to the Branch."""
    from lionagi.conversation._answering import answer_in
    from lionagi.conversation._messages import _instruction_of

    if param._is_sentinel(param.response_format):
        return None, None, why, None
    form, made = form_of(param.response_format)
    answer = await answer_in(
        form,
        branch,
        _instruction_of(
            _ASKED,
            context=[{"text": text}, {"what is wrong with it as it is": why}],
            sender=branch.user,
            recipient=branch.id,
        ),
        read=reader(form, param, structure),
        model=branch.parse_model if param._is_sentinel(param.imodel) else param.imodel,
        shown=(),
        turns=turns_of(param),
        record=False,
    )
    if answer.value is None:
        return None, None, answer.why, answer.unfit
    answer.message.metadata.update(is_parsed=True, original_text=text)
    return made(answer.value), answer.message, "", None


def _validate_dict_or_model(
    text: str,
    response_format: type[BaseModel] | dict | Any,
    fuzzy_match_params: FuzzyMatchKeysParams | dict | None = None,
):
    try:
        d_ = extract_json(text, fuzzy_parse=True, return_one_if_single=False)
        dict_ = None
        if d_:
            dict_ = to_list(d_, flatten=True)[0]
        dict_ = read_fields(dict_, response_format, fuzzy_match_params)
        if is_pydantic_model_class(response_format):
            # Isolated from the extraction steps above: by here the JSON was
            # recovered, so anything raised is the schema rejecting the data.
            try:
                return response_format.model_validate(dict_)
            except PydanticValidationError as e:
                raise SchemaRejectedError(f"Failed to parse text: {e}", validation_error=e) from e
        return dict_

    except ParseError:
        raise
    except Exception as e:
        raise ExtractionError(f"Failed to parse text: {e}") from e
