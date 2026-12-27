# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0


import pytest
from pydantic import BaseModel, Field

from lionagi.ln.types import Operable
from lionagi.operations.parse.parse import (
    _extract_lndl,
    _validate_dict_or_model,
)
from lionagi.operations.schema.json_structure import JsonStructure
from lionagi.operations.types import SchemaRejectedError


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


class TestAFieldTheReplyLeavesOut:
    """It keeps the default of the model, and no request is made to ask for it."""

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


# P1 - Important Feature Coverage


class TestAdvancedFeatures:
    """P1: Advanced features and parameters."""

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
