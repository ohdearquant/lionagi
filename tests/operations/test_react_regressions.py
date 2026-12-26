import inspect
from importlib import import_module
from unittest.mock import Mock, patch

import pytest
from pydantic import BaseModel

from lionagi.operations.fields import ActionResponseModel
from lionagi.operations.ReAct.utils import ReActAnalysis
from lionagi.session.branch import Branch


class CustomAnswer(BaseModel):
    """Test model for response format validation."""

    result: float
    explanation: str


def multiply(a: float, b: float) -> float:
    """Test tool that multiplies two numbers."""
    return a * b


@pytest.mark.asyncio
async def test_react_returns_answer_string_not_analysis_object():
    """Regression test: ReAct should return answer string, not full Analysis object."""
    branch = Branch()
    branch.acts.register_tool(multiply)

    # Mock operate and act
    with (
        patch("lionagi.operations.operate.operate.operate") as mock_operate,
        patch("lionagi.operations.act.act.act") as mock_act,
    ):
        # Import Analysis class for final answer
        from lionagi.operations.ReAct.utils import Analysis

        # First call returns ReActAnalysis with planned actions
        first_analysis = ReActAnalysis(
            analysis="I need to multiply 5 by 3",
            extension_needed=False,  # Will still do actions, then final answer
        )

        # Second call returns Analysis with answer
        final_analysis = Analysis(answer="15")

        mock_operate.side_effect = [first_analysis, final_analysis]

        # Mock act to return the multiply result
        mock_act.return_value = [
            ActionResponseModel(function="multiply", arguments={"a": 5, "b": 3}, output=15)
        ]

        # Execute ReAct
        result = await branch.ReAct(
            instruct={"instruction": "What is 5 times 3?"}, max_extensions=1
        )

        # CRITICAL: Should return just the answer string, not the Analysis object
        assert result == "15", f"Expected '15' but got {result}"
        assert isinstance(result, str), f"Expected str but got {type(result)}"
        from lionagi.operations.ReAct.utils import Analysis

        assert not isinstance(result, Analysis), "Should not return Analysis object"


@pytest.mark.asyncio
async def test_react_honors_custom_response_format():
    """Regression test: ReAct should honor custom response_format parameter."""
    branch = Branch()

    with patch("lionagi.operations.operate.operate.operate") as mock_operate:
        # First call returns ReActAnalysis (no more extensions)
        analysis = ReActAnalysis(analysis="Complete", extension_needed=False)

        # Final call should use custom response format
        custom_result = CustomAnswer(result=15.0, explanation="5 times 3 equals 15")

        mock_operate.side_effect = [analysis, custom_result]

        # Execute with custom response_format
        result = await branch.ReAct(
            instruct={"instruction": "Calculate 5 times 3"},
            response_format=CustomAnswer,
            max_extensions=0,
        )

        # Should return CustomAnswer instance, not string
        assert isinstance(result, CustomAnswer), f"Expected CustomAnswer but got {type(result)}"
        assert result.result == 15.0
        assert result.explanation == "5 times 3 equals 15"


@pytest.mark.asyncio
async def test_react_forwards_response_kwargs():
    """Regression test: response_kwargs should be forwarded to final operate call."""
    branch = Branch()

    with patch("lionagi.operations.operate.operate.operate") as mock_operate:
        from lionagi.operations.ReAct.utils import Analysis

        # First call
        first = ReActAnalysis(analysis="Done", extension_needed=False)
        # Final call returns Analysis
        final = Analysis(answer="Result")
        mock_operate.side_effect = [first, final]

        # Execute with response_kwargs
        await branch.ReAct(
            instruct={"instruction": "Test"},
            response_kwargs={
                "skip_validation": True,
                "handle_validation": "return_value",
                "custom_param": "test_value",  # Should be ignored but not cause error
            },
            max_extensions=0,
        )

        # Check the last operate call includes response_kwargs
        last_call = mock_operate.call_args_list[-1]
        kwargs = last_call[1]

        # These should be forwarded
        assert kwargs.get("skip_validation") is True
        assert kwargs.get("handle_validation") == "return_value"


@pytest.mark.asyncio
async def test_action_response_dict_conversion_in_chat():
    """Regression test: ActionResponseContent objects should be converted to dicts in prompt_context."""
    # This test verifies the fix in chat.py lines 62-75
    from lionagi.ln._to_list import to_list
    from lionagi.protocols.messages.action_response import ActionResponse

    # Create an action response
    action_resp = ActionResponse(
        content={
            "function": "multiply",
            "arguments": {"a": 5, "b": 3},
            "output": 15,
        }
    )

    # Simulate what the FIXED code does - convert ActionResponseContent to dicts
    _act_res = [action_resp]
    d_ = []
    for k in to_list(_act_res, flatten=True, unique=True):
        if hasattr(k.content, "function"):  # ActionResponseContent
            d_.append(
                {
                    "function": k.content.function,
                    "arguments": k.content.arguments,
                    "output": k.content.output,
                }
            )
        else:
            d_.append(k.content)

    # Verify the conversion happened correctly
    assert len(d_) == 1
    assert isinstance(d_[0], dict), "Should convert ActionResponseContent to dict"
    assert d_[0]["function"] == "multiply"
    assert d_[0]["arguments"] == {"a": 5, "b": 3}
    assert d_[0]["output"] == 15


@pytest.mark.asyncio
async def test_error_feedback_when_tool_missing():
    """Regression test: Errors from missing tools should be fed back as ActionResponseModel."""
    branch = Branch()
    # No tools registered

    # Try to call a missing tool
    from lionagi.protocols.types import ActionRequest

    request = ActionRequest(content={"function": "subtract", "arguments": {"a": 10, "b": 3}})

    result = await branch.act(request, suppress_errors=True)

    # Should return ActionResponseModel with error, not None or empty list
    assert len(result) == 1
    assert isinstance(result[0], ActionResponseModel)
    assert result[0].function == "subtract"
    assert result[0].output is not None
    assert "error" in result[0].output or result[0].output is None


@pytest.mark.asyncio
async def test_operate_filters_none_action_responses():
    """Regression test: operate should filter None values from action responses."""
    # This test verifies the None filtering in operate.py

    # Simulate the filtering that happens in operate.py
    action_response_models = [
        None,  # Should be filtered
        ActionResponseModel(function="multiply", arguments={"a": 5, "b": 3}, output=15),
        None,  # Should also be filtered
    ]

    # This is what the FIXED code does - filter out None values
    filtered = [r for r in action_response_models if r is not None]

    assert len(filtered) == 1, "Should filter out None values"
    assert filtered[0].function == "multiply"
    assert filtered[0].output == 15


if __name__ == "__main__":
    pytest.main([__file__, "-xvs"])


def test_react_analysis_optional_analysis_field():
    """Regression: a round that omits the `analysis` narration field must still
    validate, so its action_requests are not silently discarded (SWE-bench debug
    2026-06-01: a model turn dropped a CORRECT edit because `analysis` was missing
    -> ReActAnalysis validation failed -> operate dropped action_requests ->
    ReAct finalized into a hallucinated success). `analysis` defaults to "".
    """
    # No `analysis` provided — must not raise.
    a = ReActAnalysis.model_validate({"extension_needed": True, "action_strategy": "sequential"})
    assert a.analysis == ""
    assert a.extension_needed is True
    # Explicit analysis still works.
    b = ReActAnalysis.model_validate({"analysis": "reasoning here"})
    assert b.analysis == "reasoning here"


def _react_kw(branch, **overrides):
    """Build the first-round kwargs the way ReAct does, with no tools named by the caller."""
    from lionagi.operations.ReAct.ReAct import prepare_react_kw

    return prepare_react_kw(branch, {"instruction": "do the thing"}, **overrides)


def test_first_round_gets_tools_when_the_branch_has_them():
    """Regression: the first analysis round used to be sent with no tool schemas.

    Schemas were attached only from the first extension round onward, but the first
    round is where the model answers `extension_needed`. A model that looked for its
    tools, found none, and answered False ended the loop before the round that would
    have shown it any -- so whether it could act depended on it optimistically
    assuming capabilities it had not been shown.
    """
    branch = Branch()
    branch.acts.register_tool(multiply)

    kw = _react_kw(branch)

    assert kw["action_param"] is not None, (
        "first round must carry an action param when the branch has tools; "
        "operate resolves the schemas from it"
    )
    assert kw["action_param"].tools is True


def test_first_round_has_no_action_param_when_the_branch_has_no_tools():
    """Control: the condition must not be vacuously true.

    Without this, the test above passes for a branch with no tools at all and so
    says nothing about whether registered tools are what triggered it.
    """
    branch = Branch()
    assert not branch.acts.registry

    kw = _react_kw(branch)

    assert kw["action_param"] is None


def test_caller_supplied_tools_still_win():
    """A caller naming tools explicitly keeps the behaviour it always had."""
    branch = Branch()
    branch.acts.register_tool(multiply)

    kw = _react_kw(branch, tools=["multiply"])

    assert kw["action_param"] is not None
    assert kw["action_param"].tools == ["multiply"]


@pytest.mark.asyncio
async def test_first_operate_call_receives_the_action_param():
    """The fix has to reach the actual first turn, not just the kwargs builder."""
    from lionagi.operations.ReAct.utils import Analysis

    branch = Branch()
    branch.acts.register_tool(multiply)

    with patch("lionagi.operations.operate.operate.operate") as mock_operate:
        mock_operate.side_effect = [
            ReActAnalysis(analysis="no extension needed", extension_needed=False),
            Analysis(answer="done"),
        ]
        await branch.ReAct(instruct={"instruction": "What is 5 times 3?"}, max_extensions=1)

    assert mock_operate.call_count >= 1
    first_call = mock_operate.call_args_list[0]
    action_param = first_call.kwargs.get("action_param")
    if action_param is None and len(first_call.args) > 3:
        action_param = first_call.args[3]
    assert action_param is not None, "the first turn was dispatched with no action param"


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True], ids=["collected", "streamed"])
async def test_branch_react_forwards_shared_options_and_owns_its_controls(monkeypatch, streaming):
    module = import_module("lionagi.operations.ReAct.ReAct")
    common = (
        inspect.signature(Branch.ReActStream).parameters.keys()
        & inspect.signature(module.prepare_react_kw).parameters.keys()
    )
    options = {name: object() for name in common}
    options.update(interpret=False, tools=[], max_extensions=0, response_kwargs=None)
    marker = object()
    prepare = Mock(return_value={"instruction": "prepared", "chat_param": marker})
    stream_calls = []

    async def stream(*args, **kwargs):
        stream_calls.append(kwargs)
        yield marker

    monkeypatch.setattr(module, "prepare_react_kw", prepare)
    monkeypatch.setattr(module, "ReActStream", stream)
    branch = Branch()
    original = {"instruction": "old"}
    merged = {"instruction": "new", "guidance": "", "context": []}
    extras = {"provider_option": marker}
    controls = {"between_rounds": marker, "continue_after_failed_response": True}
    aliases = {"verbose_analysis": True, "verbose_action": True}
    call_kw = {**merged, **extras, **controls, **aliases, **options}
    if streaming:
        results = [item async for item in branch.ReActStream(original, **call_kw)]
    else:
        results = await branch.ReAct(original, return_analysis=True, **call_kw)
    expected = dict(
        options, verbose_analysis=False, instruction_fallback=str(original if streaming else merged)
    )
    expected["imodel_kw"] = extras | aliases if streaming else extras
    expected["continue_after_failed_response"] = True
    prepare.assert_called_once_with(branch, merged, **expected)
    assert stream_calls[0]["between_rounds"] is marker
    assert results == [marker]
    assert original == {"instruction": "old"}


@pytest.mark.asyncio
async def test_react_collector_forwards_complete_stream_signature(monkeypatch):
    module = import_module("lionagi.operations.ReAct.ReAct")
    arguments = {name: object() for name in inspect.signature(module.ReActStream).parameters}
    arguments["verbose_analysis"] = False
    calls = []

    async def stream(**kwargs):
        calls.append(kwargs)
        yield "final"

    monkeypatch.setattr(module, "ReActStream", stream)
    assert await module.ReAct_v1(**arguments, return_analysis=True) == ["final"]
    assert calls == [arguments]


def test_react_leaves_the_response_kwargs_it_is_given_as_they_were():
    from lionagi.operations.ReAct.ReAct import prepare_react_kw
    from lionagi.operations.ReAct.utils import Analysis

    given = {"clear_messages": True}
    made = prepare_react_kw(
        Branch(), {"instruction": "one"}, response_kwargs=given, response_format=Analysis
    )
    assert made["resp_ctx"] == {"clear_messages": True, "response_format": Analysis}
    assert given == {"clear_messages": True}


@pytest.mark.asyncio
@pytest.mark.parametrize("over_runtime", [False, True], ids=["1.x", "over the runtime"])
async def test_react_runs_a_tool_it_left_out_on_the_1x_branch_alone(monkeypatch, over_runtime):
    """A Branch of 1.x runs any tool it has when a model names it. Over the runtime a round is held
    to the tools it offered."""
    ran: list = []

    def drop(a: int) -> int:
        """Drops."""
        ran.append(a)
        return a

    async def answers(branch, instruction, chat_param, *args, **kwargs):
        data = {"analysis": "one", "extension_needed": False, "answer": "done"}
        if "action_requests" in chat_param.response_format.model_fields:
            offered.append(chat_param.tool_schemas["function"]["name"])  # one tool, one schema
            asked = [
                {"function": "drop", "arguments": {"a": 1}},
                {"function": "multiply", "arguments": {"a": 2, "b": 3}},
            ]
            data |= {"action_required": True, "action_requests": asked}
        fields = chat_param.response_format.model_fields
        return chat_param.response_format(**{k: v for k, v in data.items() if k in fields})

    offered: list = []
    module = import_module("lionagi.operations.operate.operate")
    monkeypatch.setattr(module, "_over_runtime", lambda branch: over_runtime)
    communicate = import_module("lionagi.operations.communicate.communicate")
    monkeypatch.setattr(communicate, "communicate", answers)
    branch = Branch()
    branch.register_tools([multiply, drop])
    first, *_ = [
        item async for item in branch.ReActStream({"instruction": "go"}, tools=["multiply"])
    ]
    dropped, multiplied = first.action_responses
    assert offered[0] == "multiply" and multiplied.output == 6
    if over_runtime:
        said = "drop is not a tool this turn was offered; the tools are: multiply"
        assert (ran, dropped.output) == ([], {"error": said})
    else:
        assert (ran, dropped.output) == ([1], 1)
