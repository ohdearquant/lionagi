import pytest
from pydantic import BaseModel

from lionagi.session.branch import Branch
from lionagi.testing import LionAGIMockFactory


def make_mocked_branch_for_communicate():
    """Returns a Branch whose chat_model.invoke yields a JSON string response."""
    return LionAGIMockFactory.create_mocked_branch(
        name="BranchForTests_Communicate",
        user="tester_fixture",
        response='{"data":"mocked_response_string"}',
        model="gpt-4.1-mini",
    )


@pytest.mark.asyncio
async def test_communicate_no_validation():
    """
    If skip_validation=True, branch.communicate(...) should directly return the raw string.
    """
    branch = make_mocked_branch_for_communicate()

    result = await branch.communicate(instruction="User says hi", skip_validation=True)
    assert result == '{"data":"mocked_response_string"}'

    # If your updated code doesn't store messages, or does so differently, adjust accordingly:
    assert len(branch.messages) == 2


@pytest.mark.asyncio
async def test_communicate_with_model_validation():
    """
    If we provide a request_model, the final response is parsed into that model.
    """

    class MySimpleModel(BaseModel):
        data: str = "default_data"

    branch = make_mocked_branch_for_communicate()

    parsed = await branch.communicate(
        instruction="Send typed output",
        response_format=MySimpleModel,
    )
    # We'll assume your code sets parsed.data = "mocked_response_string"
    assert parsed.data == "mocked_response_string"
    assert len(branch.messages) == 2


@pytest.mark.asyncio
async def test_communicate_wraps_parse_value_error_with_context(monkeypatch):
    from unittest.mock import AsyncMock, patch

    from pydantic import BaseModel as PydanticBaseModel

    class AnswerModel(PydanticBaseModel):
        answer: str

    branch = make_mocked_branch_for_communicate()

    # parse is imported locally inside communicate(); patch at source module
    with patch(
        "lionagi.operations.parse.parse.parse",
        new=AsyncMock(side_effect=ValueError("bad parse")),
    ):
        with pytest.raises(ValueError, match="bad parse"):
            await branch.communicate(
                instruction="some instruction",
                response_format=AnswerModel,
            )


@pytest.mark.asyncio
async def test_communicate_clear_messages_clears_before_turn():
    branch = make_mocked_branch_for_communicate()
    branch.msgs.add_message(
        instruction="pre-existing",
        sender=branch.user or "user",
        recipient=branch.id,
    )
    assert len(branch.messages) >= 1

    await branch.communicate(
        instruction="new instruction",
        clear_messages=True,
        skip_validation=True,
    )

    # After clear + 1 turn: exactly instruction + assistant_response = 2
    assert len(branch.messages) == 2


# Coverage gap tests for communicate.py lines 48, 60, 71-76, 158-160, 169-178

import warnings

from lionagi.operations.communicate.communicate import prepare_communicate_kw


class SomeModel(BaseModel):
    data: str = "default"


def test_prepare_communicate_kw_high_retries_capped():
    """Lines 71-76: num_parse_retries > 5 → UserWarning and capped to 5."""
    branch = make_mocked_branch_for_communicate()
    with pytest.warns(UserWarning, match="num_parse_retries"):
        kw = prepare_communicate_kw(branch, num_parse_retries=10, response_format=SomeModel)
    assert kw["parse_param"].alcall_params.retry_attempts == 5


@pytest.mark.asyncio
async def test_capped_parse_retries_limit_endpoint_calls(monkeypatch):
    from lionagi.ln import AlcallParams
    from lionagi.operations.parse.parse import parse
    from lionagi.testing import TestBranch

    monkeypatch.setattr(
        "lionagi.operations._defaults._PARSE_CALL",
        AlcallParams(retry_initial_delay=0, throttle_period=0),
    )
    branch = TestBranch.from_text(["not valid JSON"] * 10, log_config={"auto_save_on_exit": False})
    with pytest.warns(UserWarning, match="num_parse_retries"):
        kw = prepare_communicate_kw(branch, num_parse_retries=10, response_format=SomeModel)
    with pytest.raises(ValueError, match="Failed to parse response"):
        await parse(branch, "not valid JSON", kw["parse_param"])
    assert len(TestBranch.calls(branch)) == 6  # Initial parse call plus five retries.


@pytest.mark.asyncio
async def test_communicate_updates_metadata_when_res2_is_assistant_response():
    """Lines 158-160: parse returns (out, AssistantResponse) → metadata updated."""
    from unittest.mock import AsyncMock, patch

    from lionagi.protocols.messages.assistant_response import AssistantResponse

    branch = make_mocked_branch_for_communicate()
    fake_out = SomeModel(data="parsed")
    fake_res2 = AssistantResponse.from_response("parsed")

    original_responses = []

    async def parsed_response(branch, text, parse_param, **kwargs):
        response = next(m for m in branch.messages if isinstance(m, AssistantResponse))
        original_responses.append((response, response.model_response))
        return fake_out, fake_res2

    with patch(
        "lionagi.operations.parse.parse.parse",
        new=AsyncMock(side_effect=parsed_response),
    ):
        result = await branch.communicate(
            instruction="test",
            response_format=SomeModel,
        )
    assert result == fake_out
    assert len(original_responses) == 1
    stored, original = original_responses[0]
    assert original != fake_res2.model_response
    assert stored.metadata["original_model_response"] == original
    assert stored.metadata["model_response"] == fake_res2.model_response


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("replacement", "expected"),
    [
        ("repaired", None),
        ({"content": [{"type": "tool_use"}]}, {"text_present": False, "tool_call": True}),
        ({"choices": [{"message": {}}]}, {"text_present": False, "tool_call": False}),
    ],
)
async def test_repair_replaces_blank_reply_evidence_before_persistence(replacement, expected):
    from unittest.mock import AsyncMock, patch

    from lionagi.protocols.messages import AssistantResponse

    branch = LionAGIMockFactory.create_mocked_branch(response={"content": " "})
    repair = AssistantResponse.from_response(replacement)
    writes = []

    async def capture(message):
        writes.append(message.to_dict(mode="db"))

    branch._persist_message_update = capture
    with patch(
        "lionagi.operations.parse.parse.parse",
        new=AsyncMock(return_value=(SomeModel(data="parsed"), repair)),
    ):
        await branch.communicate(instruction="test", response_format=SomeModel)
    (stored,) = writes
    meta = stored["node_metadata"]
    assert meta["original_text"] == " "
    assert meta["original_model_response"] == {"content": " "}
    assert meta["model_response"] == replacement
    assert stored["content"]["assistant_response"] == repair.response
    if expected is None:
        assert "reply_evidence" not in meta
    else:
        assert meta["reply_evidence"] == expected


@pytest.mark.asyncio
async def test_communicate_with_request_fields_returns_dict():
    """Lines 169-178: request_fields path → fuzzy_validate_mapping → dict."""
    branch = make_mocked_branch_for_communicate()
    # Mocked response is '{"data":"mocked_response_string"}'
    result = await branch.communicate(
        instruction="give me data",
        request_fields={"data": str},
        skip_validation=False,
    )
    assert isinstance(result, dict)


@pytest.mark.asyncio
async def test_communicate_plain_returns_raw_response():
    """Line 178: no response_format, no request_fields → return res.response."""
    branch = make_mocked_branch_for_communicate()
    result = await branch.communicate(instruction="hello")
    assert result == '{"data":"mocked_response_string"}'
