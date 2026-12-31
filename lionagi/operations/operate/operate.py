# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

from collections.abc import Mapping
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, JsonValue

from lionagi._errors import ConfigurationError
from lionagi.ln import AlcallParams, is_pydantic_model_class
from lionagi.protocols.generic import ID
from lionagi.protocols.messages import Instruction, SenderRecipient

from .._answer import acted_class, declared, filled, form_class, request_class, response_class
from .._asking import ask, unparsed
from .._defaults import STANDARD_REMOVED_KWARGS, make_parse_param
from ..fields import Instruct
from ..types import (
    ActionParam,
    ChatParam,
    ExtractionError,
    HandleValidation,
    Middle,
    ParseParam,
    SchemaRejectedError,
)

if TYPE_CHECKING:
    from lionagi.conversation import Branch, iModel
    from lionagi.conversation._answering import Calls
    from lionagi.protocols.action.tool import ToolRef


def prepare_operate_kw(
    branch: "Branch",
    *,
    instruct: Instruct | None = None,
    instruction: Instruction | JsonValue = None,
    guidance: JsonValue = None,
    context: JsonValue = None,
    sender: SenderRecipient = None,
    recipient: SenderRecipient = None,
    progression: ID.IDSeq | None = None,
    chat_model: "iModel | None" = None,
    invoke_actions: bool = True,
    tool_schemas: list[dict] | None = None,
    images: list | None = None,
    image_detail: Literal["low", "high", "auto"] | None = None,
    parse_model: "iModel | None" = None,
    skip_validation: bool = False,
    handle_validation: HandleValidation = "return_value",
    tools: "ToolRef | None" = None,
    response_format: type[BaseModel] | None = None,
    actions: bool = False,
    reason: bool = False,
    call_params: AlcallParams | None = None,
    action_strategy: Literal["sequential", "concurrent"] = "concurrent",
    verbose_action: bool = False,
    field_models: list[type[BaseModel]] | None = None,
    clear_messages: bool = False,
    middle: Middle | None = None,
    **kwargs,
) -> dict:
    from .._guards import reject_removed_kwargs

    reject_removed_kwargs(kwargs, STANDARD_REMOVED_KWARGS, where="operate")

    chat_model = chat_model or branch.chat_model
    parse_model = parse_model or chat_model

    if isinstance(instruct, dict):
        instruct = Instruct(**instruct)

    instruct = instruct or Instruct(
        instruction=instruction,
        guidance=guidance,
        context=context,
    )

    if reason:
        instruct.reason = True
    if actions:
        instruct.actions = True
        if action_strategy:
            instruct.action_strategy = action_strategy

    chat_param = ChatParam(
        guidance=instruct.guidance,
        context=instruct.context,
        sender=sender or branch.user or "user",
        recipient=recipient or branch.id,
        response_format=response_format,
        progression=progression,
        tool_schemas=tool_schemas,
        images=images,
        image_detail=image_detail,
        plain_content=None,
        imodel=chat_model,
        imodel_kw=kwargs,
    )

    parse_param = None
    if response_format and not skip_validation:
        parse_param = make_parse_param(
            response_format, parse_model, handle_validation=handle_validation
        )

    action_param = None
    if instruct.actions or actions:
        from ..act.act import _get_default_call_params

        action_param = ActionParam(
            action_call_params=call_params or _get_default_call_params(),
            tools=tools,
            strategy=action_strategy or instruct.action_strategy or "concurrent",
            suppress_errors=True,
            verbose_action=verbose_action,
        )

    return {
        "instruction": instruct.instruction,
        "chat_param": chat_param,
        "parse_param": parse_param,
        "action_param": action_param,
        "handle_validation": handle_validation,
        "invoke_actions": invoke_actions,
        "skip_validation": skip_validation,
        "clear_messages": clear_messages,
        "middle": middle,
        "field_models": field_models,
        "reason": instruct.reason,
    }


async def operate(
    branch: "Branch",
    instruction: JsonValue | Instruction,
    chat_param: ChatParam,
    action_param: ActionParam | None = None,
    parse_param: ParseParam | None = None,
    handle_validation: HandleValidation = "return_value",
    invoke_actions: bool = True,
    skip_validation: bool = False,
    clear_messages: bool = False,
    reason: bool = False,
    field_models: list[type[BaseModel]] | None = None,
    middle: Middle | None = None,
) -> BaseModel | dict | str | None:
    """The answer of the model, or of a `middle` in its place, with the calls made for it."""
    _cctx = chat_param
    _pctx = (
        parse_param.with_updates(handle_validation="return_value")
        if parse_param
        else ParseParam(
            response_format=chat_param.response_format,
            imodel=branch.parse_model,
            handle_validation="return_value",
        )
    )

    asks_once = middle is not None or skip_validation
    if asks_once and not invoke_actions:
        action_param = None

    # get_tool_schema returns {"tools": [...]}, but Instruction.tool_schemas expects a flat list — unwrap.
    if tools := (action_param.tools or True) if action_param else None:
        tool_schemas = branch._action_manager.get_tool_schema(tools=tools)
        if isinstance(tool_schemas, dict):
            tool_schemas = tool_schemas.get("tools", [])
        _cctx = _cctx.with_updates(tool_schemas=tool_schemas)
        # fixed before the model is asked, whatever is registered later
        schemas = [tool_schemas] if isinstance(tool_schemas, dict) else tool_schemas
        offered = [schema["function"]["name"] for schema in schemas]
        action_param = action_param.with_updates(offered=frozenset(offered))

    model_class = None
    if chat_param.response_format is not None:
        if is_pydantic_model_class(chat_param.response_format):
            model_class = chat_param.response_format
        elif isinstance(chat_param.response_format, BaseModel):
            model_class = type(chat_param.response_format)

    answer = None
    added = declared(field_models)
    if not asks_once and (model_class or action_param or added or reason):
        if clear_messages:
            branch.msgs.clear()
        return await _in_a_run(
            branch,
            instruction,
            chat_param,
            _pctx,
            model_class,
            reason=reason,
            added=added,
            action_param=action_param,
            tools=offered if action_param else [],
            invoke_actions=invoke_actions,
            handle_validation=handle_validation,
        )

    if model_class or action_param or added or reason:
        # A model is shown the name in the title of the form, and 1.x called a form without a class this.
        name = model_class.__name__ if model_class else "Operative"
        actions = bool(action_param)
        asked = request_class(name, model_class, reason=reason, actions=actions, added=added)
        answer = response_class(name, asked, actions=actions)
        _cctx = _cctx.with_updates(response_format=answer)
        _pctx = _pctx.with_updates(response_format=answer)

    if middle is None:
        from ..communicate.communicate import communicate

        middle = communicate

    result = await middle(
        branch,
        instruction,
        _cctx,
        _pctx,
        clear_messages,
        skip_validation=skip_validation,
    )

    if skip_validation:
        return result

    if model_class and not isinstance(result, model_class):
        return _no_answer(result, model_class, handle_validation)

    if not invoke_actions:
        return result

    # Inspect ANY BaseModel result, not just model_class: actions=True with no caller response_format
    # still has a form to answer in while model_class stays None, so gating on model_class silently skips tools.
    if isinstance(result, BaseModel):
        requests = getattr(result, "action_requests", None)
        declared_strategy = _declared_strategy(result)
    elif isinstance(result, dict):
        requests = result.get("action_requests")
        declared_strategy = result.get("action_strategy")
    else:
        requests = None
        declared_strategy = None

    action_response_models = None
    if action_param and requests is not None:
        from ..act.act import act

        action_param = _narrowed(action_param, declared_strategy)
        action_response_models = await act(branch, requests, action_param)

    if not action_response_models:
        return result

    action_response_models = [r for r in action_response_models if r is not None]

    if not action_response_models:
        return result

    if branch._context_providers:
        await branch._context_providers.gather_writeback(branch, action_response_models)

    if answer is not None and isinstance(result, BaseModel):
        return answer.model_validate(
            {**result.model_dump(), "action_responses": action_response_models}
        )

    if isinstance(result, dict):
        result["action_responses"] = action_response_models
    return result


async def _in_a_run(
    branch: "Branch",
    instruction: JsonValue | Instruction,
    chat_param: ChatParam,
    parse_param: ParseParam,
    model_class: type[BaseModel] | None,
    *,
    reason: bool,
    added: tuple[type[BaseModel], ...],
    action_param: ActionParam | None,
    tools: list[str],
    invoke_actions: bool,
    handle_validation: HandleValidation,
) -> BaseModel | str | None:
    """The answer in the form asked for, after the calls the model made for it (ADR-0163 D5)."""
    name = model_class.__name__ if model_class else "Operative"
    form = form_class(name, model_class, reason=reason, added=added)
    calls = None
    if action_param:
        calls = _calls(action_param, tools, invoke_actions)
        chat_param = chat_param.with_updates(tool_schemas=None)  # they are the commands of the run
    parse_param = parse_param.with_updates(response_format=form)
    answer = await ask(branch, instruction, chat_param, parse_param, form, calls=calls)
    if answer.why:
        result = unparsed(answer.text, answer.why, answer.unfit, model_class or form)
        return _no_answer(result, model_class or form, handle_validation)
    if form is None and not answer.calls:
        return answer.text  # there is no form to fit, so what the model said is the answer

    value = answer.value
    results = [response for _, response in answer.calls if response is not None]
    if action_param and invoke_actions and value is not None:
        # a form of the program's own may have a field for calls
        if (own := getattr(value, "action_requests", None)) is not None:
            from ..act.act import act

            param = _narrowed(action_param, _declared_strategy(value))
            results += [r for r in await act(branch, own, param) if r is not None]
    if results and branch._context_providers:
        await branch._context_providers.gather_writeback(branch, results)

    if calls is None:
        plain = form is model_class or reason or added
        return value if plain else filled(model_class, value)
    asked = [request for request, _ in answer.calls]
    more = {"action_required": bool(asked), "action_requests": asked, "action_responses": results}
    if form is not None:  # what the model said in a field of the form's own stays
        for field in ("action_required", "action_requests"):
            if field in form.model_fields:
                del more[field]
    return filled(acted_class(name, form), value, **more)


def _calls(param: ActionParam, tools: list[str], run: bool) -> "Calls":
    from lionagi.conversation._answering import Calls

    from ..act.act import _get_default_call_params

    if param.strategy not in ("concurrent", "sequential"):
        raise ConfigurationError("Invalid strategy. Choose 'concurrent' or 'sequential'.")
    return Calls(
        tools=tools,
        params=param.action_call_params or _get_default_call_params(),
        run=run,
        in_order=param.strategy == "sequential",
        suppress_errors=param.suppress_errors,
        verbose=param.verbose_action,
    )


def _no_answer(
    result: BaseModel | dict | str | None,
    model_class: type[BaseModel] | None,
    handle_validation: HandleValidation,
) -> BaseModel | dict | str | None:
    """What the program gets, or the error it is raised, when `result` is no answer in the form it asked for."""
    if handle_validation == "return_none":
        return None
    if handle_validation != "raise":
        return result
    expected_name = getattr(model_class, "__name__", repr(model_class))
    received_snippet = repr(result)[:200]
    if getattr(result, "failure_kind", None) == "validation":
        # JSON came back intact and the schema refused it — a distinct
        # error from the generic hint below, which blames the provider.
        raise SchemaRejectedError(
            f"Model response parsed as JSON but did not satisfy "
            f"'{expected_name}': {result.validation_error}. "
            f"Received (truncated): {received_snippet}.",
            validation_error=result.validation_error,
        )
    why = getattr(result, "reason", None) or "it holds no answer in that form"
    raise ExtractionError(
        f"Failed to parse LLM response into '{expected_name}': {why}. "
        f"Received (truncated): {received_snippet}."
    )


def _declared_strategy(result: BaseModel) -> str | None:
    # Parsing fills an omitted field from the model's default, so an omitted field must
    # not read as a declaration. The parsed response records the fields it actually set,
    # so an explicit value that happens to equal the model's default (static or built by
    # a factory) still narrows, and a value a validator assigns or injects is one the
    # parsed model set, so it counts as a declaration too.
    if "action_strategy" not in result.model_fields_set:
        return None
    return getattr(result, "action_strategy", None)


def _narrowed(action_param: ActionParam, declared_strategy: str | None) -> ActionParam:
    # A turn that declares 'sequential' runs its own batch one call at a time. The
    # declaration can only narrow the prepared strategy: a caller that asked for
    # 'sequential' keeps it whatever the turn says, and a turn that declares nothing
    # keeps the prepared value. A value a validator assigns or injects is one the parsed
    # model sets and counts as a declaration. The batch stays on the caller's call
    # parameters with max_concurrent 1, so the caller's timeout, retry and throttle
    # bounds still apply to it; the calls start in request order. One difference from
    # act()'s sequential branch: with suppress_errors=False a failing call does not stop
    # the batch before the next call starts, and a call in flight when an earlier call
    # fails is cancelled rather than left running to its own end.
    if declared_strategy != "sequential" or action_param.strategy != "concurrent":
        return action_param
    from ..act.act import _get_default_call_params

    call_params = action_param.action_call_params or _get_default_call_params()
    extra_kw = call_params.kw
    if isinstance(extra_kw, Mapping) and "max_concurrent" in extra_kw:
        # default_kw() lets these extra keyword arguments override the fields, so a
        # caller's max_concurrent must be dropped for the bound to hold.
        extra_kw = {k: v for k, v in extra_kw.items() if k != "max_concurrent"}
    return action_param.with_updates(
        action_call_params=call_params.with_updates(max_concurrent=1, kw=extra_kw)
    )
