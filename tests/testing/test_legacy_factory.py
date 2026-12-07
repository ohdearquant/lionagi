# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Tests for the legacy LionAGIMockFactory API."""

from __future__ import annotations

import pytest

from lionagi.testing import (
    AsyncTestHelpers,
    LionAGIMockFactory,
    ValidationHelpers,
    load_test_data,
)


def test_create_mocked_branch():
    branch = LionAGIMockFactory.create_mocked_branch(
        name="SimpleTestBranch", response="Simple test response"
    )
    assert branch is not None
    assert branch.name == "SimpleTestBranch"
    assert branch.chat_model is not None


def test_create_mocked_imodel():
    imodel = LionAGIMockFactory.create_mocked_imodel(
        provider="openai", model="gpt-4o-mini", response="Test response"
    )
    assert imodel is not None
    assert hasattr(imodel, "invoke")


@pytest.mark.asyncio
async def test_async_branch_communication():
    branch = LionAGIMockFactory.create_mocked_branch(response="Async communication test")
    result = await branch.communicate("Test message", skip_validation=True)
    assert result == "Async communication test"


def test_test_data_loading():
    conversations = load_test_data("sample_conversations")
    assert "basic_chat" in conversations
    assert "messages" in conversations["basic_chat"]

    api_responses = load_test_data("api_responses")
    assert "successful_chat_response" in api_responses

    error_scenarios = load_test_data("error_scenarios")
    assert "api_rate_limit_error" in error_scenarios


@pytest.mark.asyncio
async def test_async_helpers_assert_eventually():
    import asyncio

    condition_met = False

    def check_condition():
        return condition_met

    async def set_condition():
        await asyncio.sleep(0.05)
        nonlocal condition_met
        condition_met = True

    task = asyncio.create_task(set_condition())
    await AsyncTestHelpers.assert_eventually(check_condition, timeout=5.0, interval=0.01)
    await task


def test_validation_helpers_node():
    branch = LionAGIMockFactory.create_mocked_branch()
    ValidationHelpers.assert_valid_node(branch)


def test_error_response_mock():
    api_call = LionAGIMockFactory.create_error_response_mock(
        error_message="Test error", error_code="test_code"
    )
    assert api_call.execution.response["error"]["message"] == "Test error"
    assert api_call.execution.response["error"]["code"] == "test_code"


def test_the_default_api_calling_mock_carries_no_request_options():
    api_call = LionAGIMockFactory.create_api_calling_mock(response_data="canned")

    assert api_call.endpoint.config.request_options is None
    assert api_call.execution.response == "canned"


def test_the_mock_factory_loads_no_chat_schema():
    # The chat request schema is provider knowledge in lionhub; the mock factory never needed it.
    import os
    import subprocess
    import sys
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join(filter(None, (str(root), env.get("PYTHONPATH"))))
    script = (
        "import sys\n"
        "from lionagi.testing import LionAGIMockFactory\n"
        "LionAGIMockFactory.create_api_calling_mock()\n"
        "loaded = sorted(name for name in sys.modules if name.endswith('._chat_schemas'))\n"
        "assert loaded == [], loaded\n"
        "print('ok')\n"
    )
    proc = subprocess.run(  # noqa: S603 -- this interpreter, a fixed program
        [sys.executable, "-c", script],
        cwd=root,
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
    )
    assert proc.returncode == 0, proc.stdout[-2000:] + proc.stderr[-2000:]
    assert proc.stdout.strip().endswith("ok")
