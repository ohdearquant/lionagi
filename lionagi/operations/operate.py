# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel

from lionagi._errors import ConfigurationError
from lionagi.conversation._models import named
from lionagi.ln import is_pydantic_model_class

from ._answering import Calls
from ._asking import ask, form_of, request_of, turn, unparsed
from ._forms import acted_class, declared, filled, form_class, request_class, response_class
from ._guards import refuse_operable, refuse_removed, refuse_schema
from ._matching import matching
from .act import CALL_PARAMS, act
from .fields import Instruct
from .types import ExtractionError, HandleValidation, SchemaRejectedError, UnparsedResponse

if TYPE_CHECKING:
    from pydantic import JsonValue

    from lionagi.conversation import Branch
    from lionagi.conversation._models import Model
    from lionagi.ln import AlcallParams
    from lionagi.protocols.action.tool import ToolRef
    from lionagi.protocols.generic import ID
    from lionagi.protocols.messages import Instruction, SenderRecipient

__all__ = ("operate",)


async def operate(
    branch: Branch,
    *,
    instruct: Instruct | dict[str, Any] | None = None,
    instruction: Instruction | JsonValue = None,
    guidance: JsonValue = None,
    context: JsonValue = None,
    plain_content: str | None = None,
    sender: SenderRecipient | None = None,
    recipient: SenderRecipient | None = None,
    progression: ID.IDSeq | None = None,
    chat_model: Model | None = None,
    parse_model: Model | None = None,
    response_format: type[BaseModel] | BaseModel | None = None,
    field_models: list[type[BaseModel]] | None = None,
    reason: bool = False,
    actions: bool = False,
    tools: ToolRef | None = None,
    tool_schemas: list[dict[str, Any]] | None = None,
    invoke_actions: bool = True,
    action_strategy: Literal["sequential", "concurrent"] = "concurrent",
    call_params: AlcallParams | None = None,
    verbose_action: bool = False,
    images: list[Any] | None = None,
    image_detail: Literal["low", "high", "auto"] | None = None,
    skip_validation: bool = False,
    handle_validation: HandleValidation = "return_value",
    clear_messages: bool = False,
    options: Mapping[str, Any] | None = None,
) -> BaseModel | dict[str, Any] | str | None:
    """`Branch.operate`. `options` are those of the requests."""
    options = dict(options or {})
    refuse_removed("operate", options)
    refuse_operable(response_format)
    if not skip_validation:  # else nobody reads the keys
        refuse_schema(response_format)
    if instruct is not None:
        given = Instruct(**instruct) if isinstance(instruct, dict) else instruct
        # what is given beside it wins, as in `ReAct`
        instruction = given.instruction if instruction is None else instruction
        guidance = given.guidance if guidance is None else guidance
        context = given.context if context is None else context
        reason, actions = reason or bool(given.reason), actions or bool(given.actions)
    model = named(chat_model, made=True) or branch.chat_model
    parser = named(parse_model, made=True) or model
    if (
        skip_validation and not invoke_actions
    ):  # the program reads the text, and runs what it asks for
        actions = False

    offered: list[str] = []
    if actions:
        # fixed before the model is asked, whatever is registered later
        tool_schemas = branch._action_manager.get_tool_schema(tools=tools or True)
        if isinstance(tool_schemas, dict):
            tool_schemas = tool_schemas.get("tools", [])
        if isinstance(tool_schemas, dict):
            tool_schemas = [tool_schemas]
        offered = [schema["function"]["name"] for schema in tool_schemas]

    kind = type(response_format) if isinstance(response_format, BaseModel) else response_format
    kind = kind if is_pydantic_model_class(kind) else None
    # a model is shown the name in the title of the form, and 1.x called a form without a class this
    name = "Operative" if kind is None else kind.__name__
    added = declared(field_models)
    more = bool(actions or reason or added)  # asked for beside the form the program named
    if clear_messages:
        branch.msgs.clear()

    shown_form = None
    if skip_validation:  # the form is in the instruction, and nobody reads the answer
        shown_form = response_format
        if kind is not None or more:
            asked = request_class(name, kind, reason=reason, actions=actions, added=added)
            shown_form = response_class(name, asked, actions=actions)
    request = request_of(
        branch,
        _said(instruction),
        guidance=_said(guidance),
        context=_said(context),
        plain_content=plain_content,
        sender=sender,
        recipient=recipient,
        shown=progression,
        response_format=shown_form,
        # the tools of a run are its commands
        tool_schemas=None if actions and not skip_validation else tool_schemas,
        images=images,
        image_detail=image_detail,
        model=model,
        options=options,
    )
    if skip_validation or not (response_format or more):
        return await turn(branch, request)

    if kind is None and not more:  # a dict: its keys are the form
        form, made = form_of(response_format)
    else:
        form, made = form_class(name, kind, reason=reason, added=added), None
    calls = None
    if actions:
        action_strategy = action_strategy or "concurrent"
        if action_strategy not in ("concurrent", "sequential"):
            raise ConfigurationError("Invalid strategy. Choose 'concurrent' or 'sequential'.")
        calls = Calls(
            tools=offered,
            params=call_params or CALL_PARAMS,
            run=invoke_actions,
            in_order=action_strategy == "sequential",
            verbose=verbose_action,
        )
    answer = await ask(
        branch,
        request,
        form,
        wanted=form if made is None else response_format,
        params=matching() if response_format else None,
        parser=parser,
        calls=calls,
    )
    if answer.why:
        wanted = response_format if made is not None else kind or form
        text = unparsed(answer.text, answer.why, answer.unfit, wanted)
        return _no_answer(text, wanted, handle_validation)
    if made is not None:
        return made(answer.value)
    if form is None and not answer.calls:
        return answer.text  # there is no form to fit, so what the model said is the answer

    value = answer.value
    results = [response for _, response in answer.calls if response is not None]
    if calls is not None and invoke_actions and value is not None:
        # a form of the program's own may have a field for calls
        if (own := getattr(value, "action_requests", None)) is not None:
            results += await _acted(branch, own, value, action_strategy, calls)
    if results and branch._context_providers:
        await branch._context_providers.gather_writeback(branch, results)

    if calls is None:
        plain = form is kind or reason or added
        return value if plain else filled(kind, value)
    asked = [request for request, _ in answer.calls]
    acted = {"action_required": bool(asked), "action_requests": asked, "action_responses": results}
    if form is not None:  # what the model said in a field of the form's own stays
        for field in ("action_required", "action_requests"):
            if field in form.model_fields:
                del acted[field]
    return filled(acted_class(name, form), value, **acted)


def _said(value: Any) -> Any:
    """None for a text of nothing but blanks."""
    return None if isinstance(value, str) and not value.strip() else value


async def _acted(
    branch: Branch, requests: Any, value: BaseModel, strategy: str, calls: Calls
) -> list[Any]:
    """The results of the calls the model wrote in the program's own form.

    An answer that says 'sequential' has its calls started one after the other. It can only narrow what the program
    chose: that keeps its 'sequential' whatever the answer says, and an answer that says nothing changes nothing. A
    value that a validator of the form sets was said. The calls stay under the program's `call_params` with
    `max_concurrent` 1, so its timeout, retries and throttle still hold.
    """
    params = calls.params
    # an omitted field has the default of the form, and that is not said
    said = "action_strategy" in value.model_fields_set and getattr(value, "action_strategy", None)
    if said == "sequential" and strategy == "concurrent":
        more = params.kw
        if isinstance(more, Mapping):  # these go over the fields
            more = {name: one for name, one in more.items() if name != "max_concurrent"}
        params = params.with_updates(max_concurrent=1, kw=more)
    made = await act(
        branch,
        requests,
        strategy=strategy,
        call_params=params,
        verbose_action=calls.verbose,
        offered=frozenset(calls.tools),
    )
    return [one for one in made if one is not None]


def _no_answer(
    text: UnparsedResponse, wanted: Any, handle_validation: HandleValidation
) -> UnparsedResponse | None:
    """What the program gets, or the error it is raised, when `text` holds no answer in the form it asked for."""
    if handle_validation == "return_none":
        return None
    if handle_validation != "raise":
        return text
    name = getattr(wanted, "__name__", repr(wanted))
    received = f"Received (truncated): {text[:200]!r}."
    if text.failure_kind == "validation":  # the JSON is whole, so it is not the provider's doing
        raise SchemaRejectedError(
            f"Model response parsed as JSON but did not satisfy '{name}': {text.validation_error}. {received}",
            validation_error=text.validation_error,
        )
    raise ExtractionError(f"Failed to parse LLM response into '{name}': {text.reason}. {received}")
