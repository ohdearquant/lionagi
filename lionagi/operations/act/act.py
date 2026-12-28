# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

import asyncio
import logging
from typing import TYPE_CHECKING, Literal, TypeVar

from pydantic import BaseModel

from lionagi._errors import ConfigurationError
from lionagi.ln import AlcallParams
from lionagi.protocols.action.tool_hooks import ActionGovernanceDeniedError
from lionagi.protocols.generic.event import EventStatus
from lionagi.protocols.messages import ActionRequest, ActionResponse
from lionagi.settings import SettingsError

from .._defaults import get_default_action_call as _get_default_call_params
from ..fields import ActionResponseModel
from ..types import ActionParam

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from lionagi.conversation import Branch

_M = TypeVar("_M", ActionRequest, ActionResponse)


async def _keep(branch: "Branch", message: _M) -> _M:
    """Store one message on the branch. It gives the loop one turn first, as the locked add of 1.x
    did, so the requests and results of calls run together are stored in the order 1.x stored
    them, and the next request shows them in that order."""
    await asyncio.sleep(0)
    return branch.msgs.add(message)


def _argument_text(arguments: object) -> str:
    """The arguments for the debug log, also when they are nested too deeply to be written."""
    try:
        return str(arguments)
    except RecursionError:
        return "<arguments too deeply nested>"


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
    branch._action_manager.not_made(name, args, "unknown" if name else "invalid")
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
    await _keep(branch, request)
    return await _keep(
        branch,
        ActionResponse.answering(
            request,
            {"error": error, "function": name, "arguments": args},
            sender=branch.id,
            recipient=branch.id,
        ),
    )


async def _act(
    branch: "Branch",
    action_request: BaseModel | dict | ActionRequest,
    suppress_errors: bool = False,
    verbose_action: bool = False,
    offered: frozenset[str] | None = None,
    stopped: list[SettingsError] | None = None,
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

    if not isinstance(_request["function"], str) or not _request["function"].strip():
        # A model can send a call whose function is null, blank or no text. Nothing can be invoked, and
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
            branch._action_manager.not_made(_request["function"], {}, "invalid")
            branch._log_manager.log({**safe_request, "error": error, "branch": str(branch.id)})
            failed_request = ActionRequest(
                content=safe_request, sender=branch.id, recipient=branch.id
            )
            await _keep(branch, failed_request)
            await _keep(
                branch,
                ActionResponse.answering(
                    failed_request,
                    {**safe_request, "error": error},
                    sender=branch.id,
                    recipient=branch.id,
                ),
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
        # No tool was looked up: which plugins are on is not known. The model can do nothing about it.
        if func_call is None and isinstance(e, SettingsError):
            if stopped is not None:
                stopped.append(e)
            raise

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
            if action_request not in branch.msgs:
                await _keep(branch, action_request)
            await _keep(
                branch,
                ActionResponse.answering(
                    action_request,
                    {
                        "error": str(e),
                        "function": _request.get("function"),
                        "arguments": _request.get("arguments"),
                    },
                    sender=branch.id,
                    recipient=branch.id,
                ),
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

    if action_request not in branch.msgs:
        await _keep(branch, action_request)
    # a call whose output is None still leaves a response, linked to its request
    await _keep(branch, ActionResponse.answering(action_request, func_call.response))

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

    # A settings error ends the operation. It is kept here too, so call_params that return
    # exceptions or a default value do not make it the result of a call.
    stopped: list[SettingsError] = []

    async def _wrapper(req):
        return await _act(branch, req, suppress_errors, verbose_action, offered, stopped)

    action_request_list = action_request if isinstance(action_request, list) else [action_request]

    results = await call_params(action_request_list, _wrapper)
    if stopped:
        raise stopped[0]
    return results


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
