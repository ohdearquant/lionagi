# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

import logging
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel

from lionagi._errors import ConfigurationError
from lionagi.ln import AlcallParams
from lionagi.protocols.action.tool_hooks import ActionGovernanceDeniedError
from lionagi.protocols.generic.event import EventStatus
from lionagi.protocols.messages import ActionRequest, ActionResponse

from .._defaults import get_default_action_call as _get_default_call_params
from ..fields import ActionResponseModel
from ..types import ActionParam

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from lionagi.conversation import Branch


def _argument_text(arguments: object) -> str:
    """The arguments for the debug log, also when they are nested too deeply to be written."""
    try:
        return str(arguments)
    except RecursionError:
        return "<arguments too deeply nested>"


def _tell(branch: "Branch", name: object, arguments: object, reason: str) -> None:
    """Tells of a call that went to no tool, as the runtime tells of one it refuses. It has no run."""
    name = name if isinstance(name, str) else ""
    call = {"run": None, "alias": name.lstrip("_") or "call", "name": name}
    args = arguments if isinstance(arguments, dict) else {}
    bus = branch.actor.bus
    bus.emit("command.requested", **call, args=args)
    bus.emit("command.settled", **call, ok=False, reason=reason, execution="not executed")


async def _not_made(
    branch: "Branch", name: str | None, arguments: object, error: str, suppress_errors: bool
) -> ActionResponseModel:
    """Record a call that names nothing it may call, with an error for its result."""
    if name is not None and isinstance(arguments, BaseModel):  # no name: they are not read
        try:
            arguments = arguments.model_dump(exclude_unset=True)
        except Exception:  # what cannot be read is left out of the refusal
            arguments = {}
    args = arguments if isinstance(arguments, dict) else {}
    _tell(branch, name, args, "unknown" if name else "invalid")
    await _refused(branch, name, args, error)
    if not suppress_errors:
        raise ValueError(error)
    return ActionResponseModel(function=name or "", arguments=args, output={"error": error})


async def _refused(branch: "Branch", name: str | None, args: dict, error: str) -> ActionResponse:
    branch._log_manager.log(
        {"error": error, "function": name, "arguments": args, "branch": str(branch.id)}
    )
    request = ActionRequest(
        content={"function": name or "", "arguments": args}, sender=branch.id, recipient=branch.id
    )
    await branch.msgs.a_add_message(action_request=request)
    return await branch.msgs.a_add_message(
        action_request=request,
        action_output={"error": error, "function": name, "arguments": args},
        sender=branch.id,
        recipient=branch.id,
    )


async def _act(
    branch: "Branch",
    action_request: BaseModel | dict | ActionRequest,
    suppress_errors: bool = False,
    verbose_action: bool = False,
    offered: frozenset[str] | None = None,
):
    _request = action_request
    if isinstance(action_request, ActionRequest):
        _request = {
            "function": action_request.function,
            "arguments": action_request.arguments,
        }
    elif isinstance(action_request, BaseModel) and set(
        action_request.__class__.model_fields.keys()
    ) >= {"function", "arguments"}:
        _request = {
            "function": action_request.function,
            "arguments": action_request.arguments,
        }
    if not isinstance(_request, dict) or not {"function", "arguments"} <= set(_request.keys()):
        raise ValueError(
            "action_request must be an ActionRequest, BaseModel with 'function'"
            " and 'arguments', or dict with 'function' and 'arguments'."
        )

    if _request["function"] is None or (
        isinstance(_request["function"], str) and not _request["function"].strip()
    ):
        # A model can send a call whose function is null or blank. Nothing can be invoked, and
        # a request message needs a name, so the call is recorded under an empty name with an
        # error result: the next round reads what was wrong instead of the run failing.
        error = "the call names no function; call a tool from tool_schemas by its name"
        return await _not_made(branch, None, _request["arguments"], error, suppress_errors)

    if offered is not None and _request["function"] not in offered:
        # Refused before the tool is looked up, so no hook is asked.
        names = ", ".join(sorted(offered)) or "none"
        error = (
            f"{_request['function']} is not a tool this turn was offered; the tools are: {names}"
        )
        return await _not_made(
            branch, _request["function"], _request["arguments"], error, suppress_errors
        )

    if isinstance(_request["arguments"], BaseModel):
        # FunctionCalling uses the same dump. Unset model fields do not reach the
        # manager; the tool's defaults apply on invocation.
        normalization_error = None
        try:
            arguments = _request["arguments"].model_dump(exclude_unset=True)
            if not isinstance(arguments, dict):
                raise TypeError("model arguments must serialize to a dictionary")
        except Exception as e:
            normalization_error = f"could not normalize action arguments ({type(e).__name__})"
        if normalization_error is not None:
            # Do not expose or reserialize arguments that could not be inspected.
            error = normalization_error
            safe_request = {"function": _request["function"], "arguments": {}}
            _tell(branch, _request["function"], {}, "invalid")
            branch._log_manager.log({**safe_request, "error": error, "branch": str(branch.id)})
            failed_request = ActionRequest(
                content=safe_request, sender=branch.id, recipient=branch.id
            )
            await branch.msgs.a_add_message(action_request=failed_request)
            await branch.msgs.a_add_message(
                action_request=failed_request,
                action_output={**safe_request, "error": error},
                sender=branch.id,
                recipient=branch.id,
            )
            if not suppress_errors:
                raise ValueError(error)
            return ActionResponseModel(
                function=_request["function"], arguments={}, output={"error": error}
            )
        _request = {**_request, "arguments": arguments}

    func_call = None
    try:
        if verbose_action:
            args_ = _argument_text(_request["arguments"])
            args_ = args_[:50] + "..." if len(args_) > 50 else args_
            logger.debug("Invoking action %s with %s.", _request["function"], args_)

        func_call = await branch._action_manager.invoke(_request)
        if verbose_action:
            logger.debug("Action %s invoked, status: %s.", _request["function"], func_call.status)

        # ActionManager.invoke() is total: failures are captured as FAILED
        # status, not raised. Every captured failure must take the error path
        # below, or it is kept as if the tool returned None.
        if func_call.status == EventStatus.FAILED:
            failure = func_call.execution.error
            if not isinstance(failure, BaseException):
                failure = RuntimeError(
                    str(failure)
                    if failure
                    else f"Action {_request['function']!r} failed without an error"
                )
            raise failure

    except Exception as e:
        from .._unrecorded import unrecorded

        # The call may have run, so it is not told to the model as one that failed.
        if unrecorded(e):
            raise

        if func_call is None:
            known = _request["function"] in branch.tools
            _tell(
                branch,
                _request["function"],
                _request["arguments"],
                "invalid" if known else "unknown",
            )
        elif not func_call._told:
            denied = isinstance(e, ActionGovernanceDeniedError)
            reason = "refused" if denied else "failed"
            _tell(branch, _request["function"], func_call.arguments, reason)

        content = {
            "error": str(e),
            "function": _request.get("function"),
            "arguments": _request.get("arguments"),
            "branch": str(branch.id),
        }
        captured_failure = func_call is not None and func_call.status == EventStatus.FAILED
        if captured_failure:
            branch._log_manager.log(func_call)
        else:
            branch._log_manager.log(content)
        if verbose_action:
            logger.error("Action %s failed, error: %s.", _request["function"], e)
        if captured_failure or suppress_errors:
            error_msg = f"Error invoking action '{_request['function']}': {e}"
            if suppress_errors:
                logging.error(error_msg)

            # Surface the failure in chat history so subsequent rounds
            # (ReAct, LNDL retries) see the error and can self-correct.
            if not isinstance(action_request, ActionRequest):
                action_request = ActionRequest(
                    content=_request,
                    sender=branch.id,
                    recipient=branch.id,
                )
            if action_request not in branch.messages:
                await branch.msgs.a_add_message(action_request=action_request)
            await branch.msgs.a_add_message(
                action_request=action_request,
                action_output={
                    "error": str(e),
                    "function": _request.get("function"),
                    "arguments": _request.get("arguments"),
                },
                sender=branch.id,
                recipient=branch.id,
            )

        if suppress_errors:
            # Ordinary failures degrade to output=None when suppressed; governance
            # denials stay visible in the returned response so the model can adapt.
            if captured_failure and not isinstance(e, ActionGovernanceDeniedError):
                return ActionResponseModel(
                    function=_request.get("function", "unknown"),
                    arguments=_request.get("arguments", {}),
                    output=None,
                )

            return ActionResponseModel(
                function=_request.get("function", "unknown"),
                arguments=_request.get("arguments", {}),
                output={"error": str(e), "message": error_msg},
            )
        raise e

    branch._log_manager.log(func_call)

    if not isinstance(action_request, ActionRequest):
        action_request = ActionRequest(
            content=_request,
            sender=branch.id,
            recipient=func_call.func_tool.id,
        )

    if action_request not in branch.messages:
        await branch.msgs.a_add_message(action_request=action_request)

    # Build the response explicitly and hand it to the manager as a response: a
    # successful call whose output is None must still leave a linked ActionResponse,
    # and an explicit response object says "the output is None" where a bare
    # action_output=None would read as an omitted keyword.
    action_response = branch.msgs.create_action_response(
        action_request=action_request,
        action_output=func_call.response,
    )
    await branch.msgs.a_add_message(
        action_request=action_request,
        action_output=func_call.response,
        action_response=action_response,
    )

    return ActionResponseModel(
        function=action_request.function,
        arguments=action_request.arguments,
        output=func_call.response,
    )


def prepare_act_kw(
    branch: "Branch",
    action_request: list | ActionRequest | BaseModel | dict,
    *,
    strategy: Literal["concurrent", "sequential"] = "concurrent",
    verbose_action: bool = False,
    suppress_errors: bool = True,
    call_params: AlcallParams = None,
):
    action_param = ActionParam(
        action_call_params=call_params or _get_default_call_params(),
        tools=None,
        strategy=strategy,
        suppress_errors=suppress_errors,
        verbose_action=verbose_action,
    )
    return {
        "action_request": action_request,
        "action_param": action_param,
    }


async def act(
    branch: "Branch",
    action_request: list | ActionRequest | BaseModel | dict,
    action_param: ActionParam,
) -> list[ActionResponse]:
    """Execute action requests with ActionParam."""
    match action_param.strategy:
        case "concurrent":
            results = await _concurrent_act(
                branch,
                action_request,
                action_param.action_call_params,
                suppress_errors=action_param.suppress_errors,
                verbose_action=action_param.verbose_action,
                offered=action_param.offered,
            )
        case "sequential":
            results = await _sequential_act(
                branch,
                action_request,
                suppress_errors=action_param.suppress_errors,
                verbose_action=action_param.verbose_action,
                offered=action_param.offered,
            )
        case _:
            raise ConfigurationError("Invalid strategy. Choose 'concurrent' or 'sequential'.")
    return results


async def _concurrent_act(
    branch: "Branch",
    action_request: list | ActionRequest | BaseModel | dict,
    call_params: AlcallParams,
    suppress_errors: bool = True,
    verbose_action: bool = False,
    offered: frozenset[str] | None = None,
) -> list:
    """Execute actions concurrently using AlcallParams."""

    async def _wrapper(req):
        return await _act(branch, req, suppress_errors, verbose_action, offered)

    action_request_list = action_request if isinstance(action_request, list) else [action_request]

    return await call_params(action_request_list, _wrapper)


async def _sequential_act(
    branch: "Branch",
    action_request: list | ActionRequest | BaseModel | dict,
    suppress_errors: bool = True,
    verbose_action: bool = False,
    offered: frozenset[str] | None = None,
) -> list:
    """Execute actions sequentially."""
    action_request = action_request if isinstance(action_request, list) else [action_request]
    results = []
    for req in action_request:
        result = await _act(branch, req, suppress_errors, verbose_action, offered)
        results.append(result)
    return results
