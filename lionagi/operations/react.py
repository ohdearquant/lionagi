# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""`Branch.ReAct` and `Branch.ReActStream`: one loop of rounds, each an `operate`, and then the answer."""

from __future__ import annotations

import json
import logging
import re
import sys
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping
from typing import TYPE_CHECKING, Any, ClassVar, Literal

from pydantic import BaseModel, Field, create_model, field_validator
from pydantic_core import to_jsonable_python

from lionagi._errors import ExecutionError
from lionagi.conversation._models import named
from lionagi.libs.schema.minimal_yaml import minimal_yaml
from lionagi.libs.validate.common_field_validators import validate_model_to_type
from lionagi.protocols.messages._context import _react_context
from lionagi.protocols.messages.instruction import Instruction

from ._forms import MayReason
from ._guards import refuse_operable, refuse_removed, refuse_schema
from ._unrecorded import unrecorded
from .fields import _FORM
from .operate import operate

if TYPE_CHECKING:
    from pydantic import JsonValue

    from lionagi.conversation import Branch
    from lionagi.conversation._models import Model
    from lionagi.protocols.messages import Instruction

__all__ = ("Analysis", "ReAct", "ReActAnalysis", "ReActStream")

logger = logging.getLogger(__name__)

_MOST_ROUNDS = 100
# what a terminal obeys instead of showing it, what turns the order of a text around, and half a character, which
# cannot be printed; a line break and a tab are text
_CONTROL = re.compile(
    r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\u061c\u200e\u200f\u2028-\u202e\u2066-\u2069\ud800-\udfff]|\r(?!\n)"
)
_EFFORT = {
    "low": "Quick concise reasoning.\n",
    "medium": "Reasonably balanced reasoning.\n",
    "high": "Thorough, try as hard as you can in reasoning.\n",
}
# what `response_kwargs` may say of the request for the answer, by the argument of `operate` it is
_OF_THE_ANSWER = {
    **{
        name: name
        for name in (
            "guidance",
            "context",
            "sender",
            "recipient",
            "progression",
            "tool_schemas",
            "images",
            "image_detail",
            "plain_content",
            "skip_validation",
            "handle_validation",
            "clear_messages",
            "reason",
            "field_models",
        )
    },
    "imodel": "chat_model",
}


class ReActAnalysis(BaseModel):
    """Where the work stands after this round, and whether it needs another."""

    # The model is shown the sentence above and the descriptions below.
    model_config = _FORM

    # The rounds left are framed as headroom, not as a countdown, which made models wrap up early.
    FIRST_EXT_PROMPT: ClassVar[str] = (
        "This is a multi-step task. You have room for up to {extensions} reason-act "
        "rounds — that is headroom to do the job well, not a target to fill or a clock "
        "to race. Plan across rounds, and within each round batch every independent "
        "tool call together (concurrent actions) so you move fast without wasting "
        "rounds. Set extension_needed=True while the task is unfinished — the normal "
        "state as you work. Set it to False ONLY once you have done the work and "
        "verified it succeeded; never for a plan or an interim summary. Stopping before "
        "the task is complete and verified is the only failure."
    )
    CONTINUE_EXT_PROMPT: ClassVar[str] = (
        "Keep going — about {extensions} rounds of headroom remain, finish "
        "properly. Batch independent tool calls in this round to stay efficient, take "
        "the next actions the task needs, and observe the results. Set "
        "extension_needed=False only once the work is genuinely done and verified."
    )
    ANSWER_PROMPT: ClassVar[str] = (
        "Given your reasoning and actions, please now provide the final answer "
        "to the user's request:\n\n{instruction}"
    )

    analysis: str = Field(
        default="",
        description=(
            "Free-form notes on progress so far. Must be consistent with"
            " the plan. Commonly used for divide_and_conquer, brainstorming, reflections, "
            "regurgitation, review_checkpoints ...etc."
        ),
    )

    extension_needed: bool = Field(
        False,
        description=(
            "True while the task is still in progress — the normal state mid-task. Set "
            "False ONLY when the work is genuinely complete and verified, never for an "
            "interim or planned answer."
        ),
    )

    action_strategy: Literal["sequential", "concurrent"] = Field(
        "concurrent",
        description=(
            "Specifies how to invoke the planned actions:\n"
            "'sequential' => Each action is run in order, \n"
            "'concurrent' => All actions run in parallel, \n"
        ),
    )

    # action_requests/action_responses are added by operate()
    # when actions=True — not defined here.


class Analysis(BaseModel):
    model_config = _FORM

    answer: str | None = None

    @field_validator("answer", mode="before")
    def _validate_answer(cls, value):
        if not value:
            return None
        if isinstance(value, str) and not value.strip():
            return None
        if not isinstance(value, str):
            raise ValueError("Answer must be a non-empty string.")
        return value.strip()


def _show(title: str, said: Any, written_as: str, most: int | None) -> None:
    """Prints what a round said: as Markdown in a notebook, in a panel where a person reads a terminal and `rich`
    is installed, and else as it is."""
    try:
        data = to_jsonable_python(said, fallback=str)
    except Exception:  # a tool may have given something that holds itself, and the round goes on
        try:
            data = repr(said)
        except Exception as error:
            data = f"<{type(said).__name__}, not shown: {type(error).__name__}>"
    if isinstance(data, str):
        written_as, text = "", data
    elif written_as == "yaml":
        text = minimal_yaml(data, drop_empties=False).strip()
    else:
        text = json.dumps(data, indent=2, ensure_ascii=False)
    text = _CONTROL.sub(lambda found: repr(found[0])[1:-1], text)
    if most is not None and len(text) > most:
        text = f"{text[:most]}...\n\n[Truncated output]"
    fence = max(["``", *re.findall("`{3,}", text)], key=len) + "`"  # no line of the text ends it
    text = f"\n### ReAct {title}:\n\n{fence}{written_as}\n{text}\n{fence}\n---------\n"

    shell = getattr(sys.modules.get("IPython"), "get_ipython", lambda: None)()
    if type(shell).__name__ == "ZMQInteractiveShell":
        from IPython.display import Markdown, display

        display(Markdown(text))
        return
    if getattr(sys.stdout, "isatty", bool)():
        try:
            from rich.console import Console
            from rich.markdown import Markdown
            from rich.padding import Padding
            from rich.panel import Panel
        except ImportError:
            pass
        else:
            console = Console()
            width = min(console.width - 4, 140)
            shown = Markdown(text, code_theme="github-dark")
            panel = Panel(shown, border_style="bright_blue", width=width, expand=False)
            console.print(Padding(panel, (0, 0, 0, 4)))
            return
    print(text)


async def ReAct(  # noqa: N802
    branch: Branch, *, return_analysis: bool = False, **given: Any
) -> Any:
    """`Branch.ReAct`: what `ReActStream` gives last, or all of it with `return_analysis`."""
    said = [one async for one in ReActStream(branch, **given)]
    return said if return_analysis else getattr(said[-1], "answer", said[-1])


async def ReActStream(  # noqa: N802
    branch: Branch,
    *,
    instruction: JsonValue = None,
    guidance: JsonValue = None,
    context: JsonValue = None,
    tools: Any = None,
    tool_schemas: Any = None,
    response_format: type[BaseModel] | BaseModel | None = None,
    intermediate_response_options: list[type[BaseModel]] | type[BaseModel] | None = None,
    intermediate_listable: bool = False,
    reasoning_effort: Literal["low", "medium", "high"] | None = None,
    extension_allowed: bool = True,
    max_extensions: int | None = 3,
    response_kwargs: dict[str, Any] | None = None,
    analysis_model: Model | None = None,
    verbose: bool = False,
    display_as: Literal["json", "yaml"] = "yaml",
    verbose_length: int | None = None,
    continue_after_failed_response: bool = False,
    between_rounds: Callable[[Branch, int], Awaitable[str | None]] | None = None,
    action_strategy: Literal["sequential", "concurrent"] = "concurrent",
    options: Mapping[str, Any] | None = None,
) -> AsyncGenerator[Any, None]:
    """`Branch.ReActStream`. `options` are those of the requests."""
    options = dict(options or {})
    refuse_removed("ReAct", options, verbose_action="1.x did not use it")
    of_answer = dict(response_kwargs or {})
    final_format = response_format or of_answer.get("response_format") or Analysis
    refuse_operable(response_format)  # now, and not when the rounds are over
    refuse_operable(final_format)
    refuse_schema(final_format)
    # The first argument of 1.x was one object with the whole task. An instruction is put into more than one prompt here,
    # so a message that is one already is not taken.
    if isinstance(instruction, Instruction) or (
        isinstance(instruction, Mapping) and "instruction" in instruction
    ):
        raise TypeError(
            "ReAct() takes the task as instruction=, guidance= and context=, and not in one object"
        )
    if instruction is None:
        said = {"guidance": guidance, "context": context}
        instruction = str({name: value for name, value in said.items() if value is not None})
    elif not isinstance(instruction, str):
        # As `operate` shows one. YAML ends a bare number with a line of dots.
        instruction = minimal_yaml(instruction).strip().removesuffix("\n...")
    model = named(analysis_model, made=True) or branch.chat_model
    if max_extensions and max_extensions > _MOST_ROUNDS:
        logger.warning("max_extensions should not exceed 100; defaulting to 100.")
        max_extensions = _MOST_ROUNDS
    left = most = max_extensions or 0 if extension_allowed else 0

    # Every round's instruction holds the caller's context, so a later call's history
    # renders a copy per earlier round and round n would send n copies of it. Each later
    # call runs with the context in `_react_context`, and the request's own preparation
    # shows it once: where the history it renders, read in that same pass, first shows an
    # instruction carrying it, leaving it out of the later ones and of the current turn
    # in that request alone. Stored instructions keep it, for any
    # other request that renders them. When that history holds none (a progression fixed
    # by the caller or curated during the run, a carrier the renderer drops, or one a
    # tool, a context provider or a final clear took away), the call attaches the context
    # as before. An instruction counts as a carrier only when its rendering shows the
    # caller's context, whoever stored it.
    once = context if isinstance(context, list) else [] if context is None else [context]

    async def shown_once(**given: Any) -> Any:
        if not once:
            return await operate(branch, **given)
        # A copy per call, emptied when the call returns: a task the call starts copies the
        # variable, and an empty list tells it the call is over.
        scope = list(once)
        token = _react_context.set(scope)
        try:
            return await operate(branch, **given)
        finally:
            scope.clear()
            _react_context.reset(token)

    def heard(title: str, said: Any) -> Any:
        if verbose:
            _show(title, said, display_as, verbose_length)
        return said

    every = {
        "guidance": guidance,
        "context": context,
        "tool_schemas": tool_schemas,
        "chat_model": model,
        "parse_model": model,
    }
    # A reason may be left out of a round: it has its analysis.
    in_round = every | {
        "response_format": ReActAnalysis,
        "field_models": [
            MayReason,
            *intermediate_fields(intermediate_response_options, intermediate_listable),
        ],
        "tools": tools,
        # The first round has the tools too. It is where the model says whether it needs another, and one that
        # sees none concludes that it has none and ends the loop.
        "actions": bool(
            tools is not None or tool_schemas is not None or branch._action_manager.registry
        ),
        "action_strategy": action_strategy,
        "options": options,
    }
    first = instruction
    if most:
        first += "\n\n" + ReActAnalysis.FIRST_EXT_PROMPT.format(extensions=most)
    analysis = await operate(branch, instruction=first, **in_round)
    rounds = 1
    yield heard(f"Round No.{rounds} Analysis", analysis)

    # one that says 'sequential' orders its own calls, and none of the round after it
    further = in_round | {"actions": True}
    if reasoning_effort:
        further["guidance"] = _EFFORT.get(reasoning_effort, "") + (guidance or "")
        further["options"] = options | {"reasoning_effort": reasoning_effort}
    while left > 0 and getattr(analysis, "extension_needed", False):
        said = await between_rounds(branch, rounds) if between_rounds else None
        if said:
            analysis = await shown_once(instruction=said, **in_round)
        else:
            prompt = (
                ReActAnalysis.FIRST_EXT_PROMPT
                if left == most
                else ReActAnalysis.CONTINUE_EXT_PROMPT
            )
            analysis = await shown_once(instruction=prompt.format(extensions=left), **further)
        rounds, left = rounds + 1, left - 1
        yield heard(f"Round No.{rounds} {'(injected)' if said else 'Analysis'}", analysis)

    last = {
        **every,
        "image_detail": "auto",
        **{to: of_answer[name] for name, to in _OF_THE_ANSWER.items() if name in of_answer},
        "options": of_answer.get("imodel_kw", options),
        "response_format": final_format,
        "instruction": ReActAnalysis.ANSWER_PROMPT.format(instruction=instruction),
    }
    try:
        if "context" in of_answer:  # the answer's own context, not the caller's
            said = await operate(branch, **last)
        else:
            said = await shown_once(**last)
        empty = isinstance(said, dict) and all(value is None for value in said.values())
        if empty and not continue_after_failed_response:
            said = branch.msgs.last_response.response
    except ExecutionError:
        # The provider, a hook or the input cap before the send refused the final call; an earlier
        # round's reply is not its answer.
        raise
    except Exception as error:
        if unrecorded(error):  # the store did not take what the call did: that is no answer either
            raise
        said = branch.msgs.last_response.response
    yield heard("Final Answer", said)


def intermediate_fields(
    options: list[type[BaseModel]] | type[BaseModel] | None, listable: bool = False
) -> list[type[BaseModel]]:
    """A class with the field a round may answer `options` in, or none when there are none."""
    if not options:
        return []
    choices = {}
    for option in options if isinstance(options, list) else [options]:
        kind = validate_model_to_type(None, option)
        name = kind.__name__.lower()
        if name in choices:
            raise ValueError(f"Field '{name}' already exists")
        choices[name] = (kind | None, ...)
    kind = create_model("IntermediateResponseOptions", **choices)
    field = Field(..., description="Intermediate deliverable outputs. fill as needed ")
    kind = list[kind] if listable else kind
    return [create_model("Intermediate", intermediate_response_options=(kind, field))]
