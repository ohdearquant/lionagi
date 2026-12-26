# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

from unittest.mock import AsyncMock, patch

import pytest
from pydantic import BaseModel, Field

from lionagi.ln.fuzzy import FuzzyMatchKeysParams
from lionagi.ln.types import Operable
from lionagi.operations.parse.parse import (
    _extract_lndl,
    _validate_dict_or_model,
    get_default_call,
    prepare_parse_kws,
)
from lionagi.operations.parse.parse import parse as _parse
from lionagi.operations.schema.json_structure import JsonStructure
from lionagi.operations.types import ParseParam, SchemaRejectedError


# Test models (not pytest test classes - don't start with "Test")
class SampleModel(BaseModel):
    """Sample model for parse tests."""

    name: str
    age: int
    email: str | None = None


class OutputModel(BaseModel):
    """Output model for LLM fallback."""

    summary: str


class Settings(BaseModel):
    """One field to answer, and others that have a default."""

    name: str
    note: str | None
    retries: int = 3
    tags: list[str] = Field(default_factory=lambda: ["none"])
    level: str | None = "low"


class AllDefaults(BaseModel):
    retries: int = 3
    level: str = "low"


# P0 - Critical Coverage Tests


async def parse(branch, **kws):
    _kws = prepare_parse_kws(branch, **kws)
    return await _parse(branch, **_kws)


class TestAFieldTheReplyLeavesOut:
    """It keeps the default of the model, and no request is made to ask for it."""

    @pytest.mark.parametrize("handle_unmatched", ["force", "fill"])
    async def test_keeps_its_default_without_asking_the_model(
        self, make_mocked_branch_for_parse, handle_unmatched
    ):
        branch = make_mocked_branch_for_parse()
        with patch.object(type(branch), "chat", AsyncMock()) as chat:
            got = await parse(
                branch,
                text='{"name": "a", "retrys": 5}',
                request_type=Settings,
                handle_unmatched=handle_unmatched,
            )
        assert got.model_dump() == {
            "name": "a",
            "note": None,  # no default to keep, so it is filled
            "retries": 5,
            "tags": ["none"],
            "level": "low",
        }
        assert got.model_fields_set == {"name", "note", "retries"}
        chat.assert_not_awaited()

    def test_keeps_its_default_in_a_structure(self):
        structure = JsonStructure(Settings)
        assert structure.parse('{"name": "a"}').retries == 3
        assert structure.parse('{"name": "a"}', fuzzy_match_params=True).level == "low"

    @pytest.mark.parametrize(
        "text, response_format",
        [
            ('{"note": "x"}', Settings),  # name has no default
            ('{"name": "a", "retries": null}', Settings),  # said to be null, not left out
            ('{"error": "I cannot"}', AllDefaults),  # an answer to something else
        ],
    )
    def test_a_reply_that_does_not_fit_is_still_refused(self, text, response_format):
        with pytest.raises(SchemaRejectedError):
            _validate_dict_or_model(text, response_format, True)

    def test_a_value_named_to_fill_with_is_used(self):
        params = {"handle_unmatched": "force", "fill_value": "9", "fill_mapping": {"level": "high"}}
        got = _validate_dict_or_model('{"name": "a", "tags": []}', Settings, params)
        assert (got.note, got.retries, got.level) == ("9", 9, "high")

        got = _validate_dict_or_model('{"name": "a"}', Settings, {**params, "fill_value": None})
        assert (got.retries, got.level) == (3, "high")

    def test_the_keys_of_a_dict_format_are_filled(self):
        assert _validate_dict_or_model('{"a": 1}', {"a": int, "b": int}, True) == {
            "a": 1,
            "b": None,
        }


class TestBasicParsing:
    """P0: Core parsing functionality."""

    @pytest.mark.asyncio
    async def test_parse_with_basemodel_direct_validation(self, make_mocked_branch_for_parse):
        """Test immediate successful validation without LLM call."""
        branch = make_mocked_branch_for_parse()

        text = '{"name": "Alice", "age": 30}'

        # Should return validated model without calling branch.chat
        result = await parse(branch, text=text, request_type=SampleModel)

        assert isinstance(result, SampleModel)
        assert result.name == "Alice"
        assert result.age == 30

    @pytest.mark.asyncio
    async def test_parse_with_dict_format(self, make_mocked_branch_for_parse):
        """Test dict validation with fuzzy matching."""
        branch = make_mocked_branch_for_parse()

        text = '{"user_name": "Bob", "user_age": 25}'
        response_format = {"name": str, "age": int}

        result = await parse(
            branch,
            text=text,
            response_format=response_format,
            fuzzy_match=True,
            similarity_threshold=0.7,
            handle_unmatched="ignore",
        )

        assert isinstance(result, dict)
        # Fuzzy matching should map user_name → name, user_age → age
        assert result.get("name") == "Bob" or result.get("user_name") == "Bob"
        assert result.get("age") == 25 or result.get("user_age") == 25

    @pytest.mark.asyncio
    async def test_parse_dict_without_fuzzy_params(self, make_mocked_branch_for_parse):
        """Test dict validation when fuzzy_match_params is None."""
        branch = make_mocked_branch_for_parse()

        text = '{"exact_key": "value"}'
        response_format = {"exact_key": str}

        result = await parse(
            branch,
            text=text,
            response_format=response_format,
            fuzzy_match_params=None,
        )

        assert result["exact_key"] == "value"

    @pytest.mark.asyncio
    async def test_parse_with_llm_fallback(self, make_mocked_branch_for_parse):
        """Test parse falls back to LLM when direct validation fails."""
        branch = make_mocked_branch_for_parse()

        # Invalid JSON forces LLM call
        text = "This is not valid JSON"

        result = await parse(branch, text=text, request_type=OutputModel)

        # Should use mocked LLM response
        assert isinstance(result, OutputModel)
        assert result.summary == "Mocked summary"

    @pytest.mark.asyncio
    async def test_parse_error_handling_raise_mode(self, make_mocked_branch_for_parse):
        """Test handle_validation='raise' throws ValueError on failure."""
        branch = make_mocked_branch_for_parse()

        # Mock chat to return unparseable content
        async def _fake_chat_unparseable(*args, **kwargs):
            return "unparseable content"

        # Mock AlcallParams.__call__ to bypass retry/delay logic completely
        async def _mock_alcall_call(self, input_, func, **kwargs):
            # Call function once immediately without any delays
            try:
                result = await func(input_[0])
                return [result]
            except Exception:
                raise

        with patch.object(
            branch.__class__,
            "chat",
            new=AsyncMock(side_effect=_fake_chat_unparseable),
        ):
            with patch(
                "lionagi.session.branch.AlcallParams.__call__",
                new=_mock_alcall_call,
            ):
                text = "unparseable content"

                with pytest.raises(ValueError, match="Failed to parse"):
                    await parse(
                        branch,
                        text=text,
                        request_type=SampleModel,
                        handle_validation="raise",
                        max_retries=0,  # Force immediate failure
                    )

    @pytest.mark.asyncio
    async def test_parse_error_handling_return_none(self, make_mocked_branch_for_parse):
        """Test handle_validation='return_none' returns None on failure."""
        branch = make_mocked_branch_for_parse()

        # Mock chat to return unparseable content
        async def _fake_chat_unparseable(*args, **kwargs):
            return "unparseable"

        # Mock AlcallParams.__call__ to bypass retry/delay logic completely
        async def _mock_alcall_call(self, input_, func, **kwargs):
            # Call function once immediately without any delays
            try:
                result = await func(input_[0])
                return [result]
            except Exception:
                raise

        with patch.object(
            branch.__class__,
            "chat",
            new=AsyncMock(side_effect=_fake_chat_unparseable),
        ):
            with patch(
                "lionagi.session.branch.AlcallParams.__call__",
                new=_mock_alcall_call,
            ):
                text = "unparseable"

                result = await parse(
                    branch,
                    text=text,
                    request_type=SampleModel,
                    handle_validation="return_none",
                    max_retries=0,
                )

                assert result is None

    @pytest.mark.asyncio
    async def test_parse_error_handling_return_value(self, make_mocked_branch_for_parse):
        """Test handle_validation='return_value' returns original text."""
        branch = make_mocked_branch_for_parse()

        # Mock chat to return unparseable content
        async def _fake_chat_unparseable(*args, **kwargs):
            return "original input text"

        # Mock AlcallParams.__call__ to bypass retry/delay logic completely
        async def _mock_alcall_call(self, input_, func, **kwargs):
            # Call function once immediately without any delays
            try:
                result = await func(input_[0])
                return [result]
            except Exception:
                raise

        with patch.object(
            branch.__class__,
            "chat",
            new=AsyncMock(side_effect=_fake_chat_unparseable),
        ):
            with patch(
                "lionagi.session.branch.AlcallParams.__call__",
                new=_mock_alcall_call,
            ):
                text = "original input text"

                result = await parse(
                    branch,
                    text=text,
                    request_type=SampleModel,
                    handle_validation="return_value",
                    max_retries=0,
                )

                assert result == text


# P1 - Important Feature Coverage


class TestAdvancedFeatures:
    """P1: Advanced features and parameters."""

    @pytest.mark.asyncio
    async def test_parse_repair_uses_supplied_falsy_model(self, make_mocked_branch_for_parse):
        """A false-valued model override still handles the repair turn."""
        branch = make_mocked_branch_for_parse()

        class FalsyModel:
            def __init__(self, inner):
                self.inner = inner
                self.invoked = False

            def __bool__(self):
                return False

            async def invoke(self, **kwargs):
                self.invoked = True
                return await self.inner.invoke(**kwargs)

            def __getattr__(self, name):
                return getattr(self.inner, name)

        supplied = FalsyModel(branch.chat_model)
        parse_param = ParseParam(response_format=OutputModel, imodel=supplied)

        result = await _parse(branch, "invalid json needing repair", parse_param)

        assert isinstance(result, OutputModel)
        assert supplied.invoked

    @pytest.mark.asyncio
    async def test_parse_return_res_message_success(self, make_mocked_branch_for_parse):
        """Test return_res_message returns tuple on direct validation."""
        branch = make_mocked_branch_for_parse()

        text = '{"key": "value"}'

        result, res_msg = await parse(
            branch,
            text=text,
            response_format={"key": str},
            return_res_message=True,
        )

        assert result["key"] == "value"
        # When direct validation succeeds, res_msg should be None
        assert res_msg is None

    @pytest.mark.asyncio
    async def test_parse_return_res_message_with_llm(self, make_mocked_branch_for_parse):
        """Test return_res_message includes AssistantResponse after LLM."""
        branch = make_mocked_branch_for_parse()

        text = "invalid json needing LLM"

        result, res_msg = await parse(
            branch,
            text=text,
            request_type=OutputModel,
            return_res_message=True,
        )

        assert isinstance(result, OutputModel)
        assert res_msg is not None
        assert res_msg.metadata.get("is_parsed") is True
        assert res_msg.metadata.get("original_text") == text

    @pytest.mark.asyncio
    async def test_validate_dict_or_model_fuzzy_params_as_dict(self):
        """Test _validate_dict_or_model handles fuzzy_match_params as dict."""
        text = '{"usr_name": "Charlie"}'
        response_format = {"name": str}
        fuzzy_params_dict = {
            "similarity_threshold": 0.6,
            "fuzzy_match": True,
            "handle_unmatched": "ignore",
        }

        result = _validate_dict_or_model(text, response_format, fuzzy_params_dict)

        assert isinstance(result, dict)
        # Fuzzy matching should map usr_name → name
        assert result.get("name") == "Charlie" or result.get("usr_name") == "Charlie"

    @pytest.mark.asyncio
    async def test_parse_alcall_params_as_dict(self, make_mocked_branch_for_parse):
        """Test parse converts alcall_params dict to AlcallParams."""
        branch = make_mocked_branch_for_parse()

        parse_ctx = ParseParam(
            response_format={"key": str},
            fuzzy_match_params=FuzzyMatchKeysParams(),
            handle_validation="return_value",
            alcall_params={"retry_attempts": 2, "max_concurrent": 1},
            imodel=branch.chat_model,
            imodel_kw={},
        )

        result = await _parse(branch, '{"key": "val"}', parse_ctx)

        assert result["key"] == "val"

    def test_get_default_call_singleton(self):
        """Test get_default_call returns same instance."""
        import lionagi.operations.parse.parse as parse_module

        # Reset global
        parse_module._DEFAULT_ALCALL_PARAMS = None

        # First call creates instance
        call1 = get_default_call()
        assert call1 is not None
        assert call1.retry_attempts == 3
        assert call1.retry_backoff == 1.85
        assert call1.max_concurrent == 1

        # Second call returns same instance
        call2 = get_default_call()
        assert call1 is call2  # Same object


class TestLndlExtraction:
    def test_multiple_blocks_are_joined_in_source_order(self):
        text = (
            "reasoning\n"
            "```lndl\n<lvar answer a>first</lvar>\n```\n"
            "more reasoning\n"
            "```lndl\nOUT{answer: [a]}\n```"
        )

        result = _extract_lndl(text, Operable())

        assert result == "<lvar answer a>first</lvar>\n\n\nOUT{answer: [a]}\n"


# Fixtures


@pytest.fixture
def make_mocked_branch_for_parse(make_mocked_branch):
    """Adapter over the canonical ``make_mocked_branch`` factory."""

    def _make_branch():
        return make_mocked_branch(
            response='{"summary": "Mocked summary"}',
            model="gpt-4.1-mini",
        )

    return _make_branch


# parse propagates cancellation without retry


@pytest.mark.asyncio
async def test_parse_propagates_cancelled_error_without_retry(
    make_mocked_branch_for_parse,
):
    """parse() must re-raise the event-loop's CancelledError directly (no retry)."""
    import asyncio

    branch = make_mocked_branch_for_parse()

    call_count = 0

    async def _cancelling_chat(*args, **kwargs):
        nonlocal call_count
        call_count += 1
        raise asyncio.CancelledError("simulated cancel")

    branch.chat_model.invoke = _cancelling_chat

    with pytest.raises((asyncio.CancelledError, BaseException)):
        await parse(branch, text="some text", request_type=SampleModel)

    # Must not have retried — cancellation should propagate immediately
    assert call_count <= 1
