# Copyright (c) 2025 - 2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Tests for custom rendering, parsing and validation."""

from typing import Any

import pytest
from pydantic import BaseModel

from lionagi.protocols.messages import (
    ActionRequest,
    ActionRequestContent,
    ActionResponse,
    ActionResponseContent,
    AssistantResponse,
    AssistantResponseContent,
    Instruction,
    InstructionContent,
)
from lionagi.protocols.messages.validators import validate_image_url


@pytest.fixture(autouse=True)
def _allow_public_image_hosts(monkeypatch):
    """Stub is_ssrf_safe -> True so example.com URLs validate without live DNS.

    SSRF rejection is covered deterministically (IP literals) in
    test_instruction_url_security; here we only test scheme/format/structure.
    """
    monkeypatch.setattr("lionagi.protocols.messages.validators.is_ssrf_safe", lambda host: True)


class TestValidateImageUrl:
    def test_valid_https_url(self):
        validate_image_url("https://example.com/image.png")  # no raise

    def test_valid_http_url(self):
        validate_image_url("http://example.com/image.jpg")  # no raise

    def test_rejects_empty_string(self):
        with pytest.raises(ValueError, match="non-empty string"):
            validate_image_url("")

    def test_rejects_none(self):
        with pytest.raises((ValueError, AttributeError)):
            validate_image_url(None)  # type: ignore[arg-type]

    def test_rejects_file_scheme(self):
        with pytest.raises(ValueError, match="http"):
            validate_image_url("file:///etc/passwd")

    def test_rejects_javascript_scheme(self):
        with pytest.raises(ValueError, match="http"):
            validate_image_url("javascript:alert('xss')")

    def test_rejects_data_scheme(self):
        with pytest.raises(ValueError, match="http"):
            validate_image_url("data:image/png;base64,abc123")

    def test_rejects_null_byte(self):
        with pytest.raises(ValueError, match="null byte"):
            validate_image_url("https://example.com/img\x00.png")

    def test_rejects_percent_encoded_null(self):
        with pytest.raises(ValueError, match="null byte"):
            validate_image_url("https://example.com/img%00.png")

    def test_rejects_missing_domain(self):
        with pytest.raises(ValueError, match="missing domain"):
            validate_image_url("https://")


class TestInstructionContentAdditions:
    def test_instruction_field(self):
        c = InstructionContent(instruction="hello world")
        assert c.instruction == "hello world"

    def test_structure_stored(self):
        c = InstructionContent(instruction="x", structure="json")
        assert c.structure is not None

    def test_role_property(self):
        from lionagi.protocols.messages.message import MessageRole

        c = InstructionContent(instruction="x")
        assert c.role == MessageRole.USER

    def test_with_updates_changes_instruction(self):
        c = InstructionContent(instruction="original")
        c2 = c.with_updates(instruction="updated")
        assert c2.instruction == "updated"
        assert c.instruction == "original"  # original unchanged

    def test_with_updates_prompt_context(self):
        c = InstructionContent(instruction="x")
        c2 = c.with_updates(prompt_context=["ctx item"])
        assert "ctx item" in c2.prompt_context

    def test_rendered_property(self):
        c = InstructionContent(instruction="hello")
        result = c.rendered
        assert "hello" in result


class TestActionRequestContentAdditions:
    def test_render_delegates_to_rendered(self):
        c = ActionRequestContent(function="my_fn", arguments={"a": 1})
        assert c.render() == c.rendered

    def test_render_compact_no_args(self):
        c = ActionRequestContent(function="search")
        assert c.render_compact() == "search()"

    def test_render_compact_with_args(self):
        c = ActionRequestContent(function="read", arguments={"path": "/tmp/x"})
        result = c.render_compact()
        assert result.startswith("read(")
        assert "path=" in result

    def test_role_property(self):
        from lionagi.protocols.messages.message import MessageRole

        c = ActionRequestContent(function="f")
        assert c.role == MessageRole.ACTION


class TestActionResponseContentAdditions:
    def test_render_delegates_to_rendered(self):
        c = ActionResponseContent(function="f", output="result text")
        assert c.render() == c.rendered

    def test_success_when_no_error(self):
        c = ActionResponseContent(function="f", output="ok")
        assert c.success is True

    def test_success_false_when_error(self):
        c = ActionResponseContent(function="f", error="something went wrong")
        assert c.success is False

    def test_render_summary_success_string(self):
        c = ActionResponseContent(function="f", output="hello")
        assert c.render_summary() == "hello"

    def test_render_summary_success_none(self):
        c = ActionResponseContent(function="f", output=None)
        assert c.render_summary() == "ok"

    def test_render_summary_error(self):
        c = ActionResponseContent(function="f", error="timeout")
        assert "error" in c.render_summary()
        assert "timeout" in c.render_summary()

    def test_render_summary_dict_output(self):
        c = ActionResponseContent(function="f", output={"key": "val"})
        summary = c.render_summary()
        assert "key" in summary

    def test_result_alias(self):
        c = ActionResponseContent(function="f", output="data")
        assert c.result == "data"

    def test_request_id_alias(self):
        c = ActionResponseContent(function="f", action_request_id="req-123")
        assert c.request_id == "req-123"

    def test_role_property(self):
        from lionagi.protocols.messages.message import MessageRole

        c = ActionResponseContent(function="f")
        assert c.role == MessageRole.ACTION


class TestAssistantResponseContentAdditions:
    def test_render_delegates_to_rendered(self):
        c = AssistantResponseContent(assistant_response="hello")
        assert c.render() == "hello"

    def test_role_property(self):
        from lionagi.protocols.messages.message import MessageRole

        c = AssistantResponseContent(assistant_response="hi")
        assert c.role == MessageRole.ASSISTANT

    def test_response_alias(self):
        c = AssistantResponseContent(assistant_response="foo")
        assert c.response == "foo"
