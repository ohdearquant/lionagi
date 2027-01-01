# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

from collections.abc import Mapping
from typing import TYPE_CHECKING, Literal, Union

from pydantic import BaseModel, JsonValue

from lionagi.ln import AlcallParams, is_pydantic_model_class
from lionagi.ln.types import Spec
from lionagi.models import FieldModel
from lionagi.protocols.generic import Progression
from lionagi.protocols.messages import Instruction, SenderRecipient

from .._defaults import STANDARD_REMOVED_KWARGS, make_parse_param
from ..fields import Instruct
from ..types import (
    ActionParam,
    ChatParam,
    ExtractionError,
    HandleValidation,
    Middle,
    ParseParam,
    RunParam,
    SchemaRejectedError,
)

if TYPE_CHECKING:
    from lionagi.service.imodel import iModel
    from lionagi.session.branch import Branch, ToolRef

    from .operative import Operative


def _specs_from_fields(field_models: list) -> dict | None:
    if not field_models:
        return None
    fields_dict = {}
    for fm in field_models:
        if isinstance(fm, FieldModel):
            spec = fm.to_spec()
        elif isinstance(fm, Spec):
            spec = fm
        else:
            raise TypeError(f"Expected FieldModel or Spec, got {type(fm)}")
        if spec.name:
            fields_dict[spec.name] = spec
    return fields_dict or None


def _over_runtime(branch: "Branch") -> bool:
    """Whether the Branch is one of lionagi 2, whose class says so. No Branch of 1.x is."""
    return getattr(type(branch), "_over_runtime", False) is True


def prepare_operate_kw(
    branch: "Branch",
    *,
    instruct: Instruct | None = None,
    instruction: Instruction | JsonValue = None,
    guidance: JsonValue = None,
    context: JsonValue = None,
    sender: SenderRecipient = None,
    recipient: SenderRecipient = None,
    progression: Progression | None = None,
    chat_model: "iModel | None" = None,
    invoke_actions: bool = True,
    tool_schemas: list[dict] | None = None,
    images: list | None = None,
    image_detail: Literal["low", "high", "auto"] | None = None,
    parse_model: "iModel | None" = None,
    skip_validation: bool = False,
    handle_validation: HandleValidation = "return_value",
    tools: "ToolRef | None" = None,
    operative: "Operative | None" = None,
    response_format: type[BaseModel] | None = None,
    actions: bool = False,
    reason: bool = False,
    call_params: AlcallParams | None = None,
    action_strategy: Literal["sequential", "concurrent"] = "concurrent",
    verbose_action: bool = False,
    field_models: list[FieldModel | Spec] | None = None,
    include_token_usage_to_model: bool = False,
    clear_messages: bool = False,
    stream_persist: bool = False,
    persist_dir: str | None = None,
    snapshot_dir: str | None = None,
    middle: Middle | None = None,
    **kwargs,
) -> dict:
    from .._guards import reject_removed_kwargs

    reject_removed_kwargs(kwargs, STANDARD_REMOVED_KWARGS, where="operate")

    chat_model = chat_model or branch.chat_model
    parse_model = parse_model or chat_model

    if isinstance(instruct, dict):
        instruct = Instruct(**instruct)

    beside = {"instruction": instruction, "guidance": guidance, "context": context}
    if instruct is None:
        instruct = Instruct(**beside)
    else:
        # as in ReAct, an argument given beside ``instruct`` wins; the caller's own is not changed
        beside = {name: value for name, value in beside.items() if value is not None}
        instruct = instruct.model_copy(update=beside)

    if reason:
        instruct.reason = True
    if actions:
        instruct.actions = True
        if action_strategy:
            instruct.action_strategy = action_strategy

    # over the runtime an agent's turn is a chat like any other, and the Branch's store keeps it
    is_cli = bool(getattr(chat_model, "is_cli", False)) and not _over_runtime(branch)
    use_run_param = is_cli or stream_persist or persist_dir is not None or snapshot_dir is not None

    param_cls = RunParam if use_run_param else ChatParam
    param_kw = dict(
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
        include_token_usage_to_model=include_token_usage_to_model,
        imodel=chat_model,
        imodel_kw=kwargs,
    )

    if use_run_param:
        param_kw["stream_persist"] = stream_persist
        if persist_dir is not None:
            param_kw["persist_dir"] = persist_dir
        if snapshot_dir is not None:
            param_kw["snapshot_dir"] = snapshot_dir
    chat_param = param_cls(**param_kw)

    parse_param = None
    if response_format and not skip_validation:
        parse_param = make_parse_param(
            response_format, parse_model, handle_validation=handle_validation
        )

    action_param = None
    if invoke_actions and (instruct.actions or actions):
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
        # Branch.operate() always sets operative=None so the single-construction block in operate() owns it.
        "operative": None,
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
    field_models: list[FieldModel | Spec] | None = None,
    operative: Union["Operative", None] = None,
    middle: Middle | None = None,
) -> BaseModel | dict | str | None:
    """Execute one branch turn via Middle, optionally parse structured output and invoke tool actions."""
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

    # get_tool_schema returns {"tools": [...]}, but Instruction.tool_schemas expects a flat list — unwrap.
    if tools := (action_param.tools or True) if action_param else None:
        tool_schemas = branch._action_manager.get_tool_schema(tools=tools)
        if isinstance(tool_schemas, dict):
            tool_schemas = tool_schemas.get("tools", [])
        _cctx = _cctx.with_updates(tool_schemas=tool_schemas)
        # fixed before the model is asked, whatever is registered later
        schemas = [tool_schemas] if isinstance(tool_schemas, dict) else tool_schemas
        offered = frozenset(schema["function"]["name"] for schema in schemas)
        action_param = action_param.with_updates(offered=offered)

    model_class = None
    if chat_param.response_format is not None:
        if is_pydantic_model_class(chat_param.response_format):
            model_class = chat_param.response_format
        elif isinstance(chat_param.response_format, BaseModel):
            model_class = type(chat_param.response_format)

    fields_dict = _specs_from_fields(field_models)

    if not operative and (model_class or action_param or fields_dict or reason):
        from .step import Step

        operative = Step.request_operative(
            base_type=model_class,
            reason=reason,
            actions=bool(action_param),
            fields=fields_dict,
        )
        operative = Step.respond_operative(operative)

        response_fmt = operative.response_type or model_class
        if response_fmt:
            _cctx = _cctx.with_updates(response_format=response_fmt)
            _pctx = _pctx.with_updates(response_format=response_fmt)

    if middle is None:
        # Transport follows the effective model's CLI flag, not the branch's —
        # otherwise a per-call CLI model on an API branch takes the non-streaming
        # path. Sentinel status, not truthiness, decides "supplied".
        effective_imodel = branch.chat_model if _cctx._is_sentinel(_cctx.imodel) else _cctx.imodel
        if not _over_runtime(branch) and (
            isinstance(_cctx, RunParam) or getattr(effective_imodel, "is_cli", False)
        ):
            from ..run.run import run_and_collect

            middle = run_and_collect
        else:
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
        match handle_validation:
            case "return_value":
                return result
            case "return_none":
                return None
            case "raise":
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
                raise ExtractionError(
                    f"Failed to parse LLM response into '{expected_name}'. "
                    f"Received (truncated): {received_snippet}. "
                    f"Hint: verify the model supports structured JSON output "
                    f"(e.g. response_format / function-calling) for this provider."
                )

    if not invoke_actions:
        return result

    # Inspect ANY BaseModel result, not just model_class: actions=True with no caller response_format
    # materializes an operative type while model_class stays None, so gating on model_class silently skips tools.
    if isinstance(result, BaseModel):
        requests = getattr(result, "action_requests", None)
        declared_strategy = getattr(result, "action_strategy", None)
        # Parsing fills an omitted field from the model's default, so an omitted field must
        # not read as a declaration. The parsed response records the fields it actually set,
        # so an explicit value that happens to equal the model's default (static or built by
        # a factory) still narrows, and a value a validator assigns or injects is one the
        # parsed model set, so it counts as a declaration too.
        if "action_strategy" not in result.model_fields_set:
            declared_strategy = None
    elif isinstance(result, dict):
        requests = result.get("action_requests")
        declared_strategy = result.get("action_strategy")
    else:
        requests = None
        declared_strategy = None

    action_response_models = None
    if action_param and requests is not None:
        from ..act.act import _get_default_call_params, act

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
        if declared_strategy == "sequential" and action_param.strategy == "concurrent":
            call_params = action_param.action_call_params or _get_default_call_params()
            extra_kw = call_params.kw
            if isinstance(extra_kw, Mapping) and "max_concurrent" in extra_kw:
                # default_kw() lets these extra keyword arguments override the fields, so a
                # caller's max_concurrent must be dropped for the bound to hold.
                extra_kw = {k: v for k, v in extra_kw.items() if k != "max_concurrent"}
            action_param = action_param.with_updates(
                action_call_params=call_params.with_updates(max_concurrent=1, kw=extra_kw)
            )

        action_response_models = await act(branch, requests, action_param)

    if not action_response_models:
        return result

    action_response_models = [r for r in action_response_models if r is not None]

    if not action_response_models:
        return result

    if branch._context_providers:
        await branch._context_providers.gather_writeback(branch, action_response_models)

    if operative is not None and isinstance(result, BaseModel):
        operative.response_model = result
        operative.update_response_model(data={"action_responses": action_response_models})
        return operative.response_model

    if isinstance(result, dict):
        result["action_responses"] = action_response_models
    return result
