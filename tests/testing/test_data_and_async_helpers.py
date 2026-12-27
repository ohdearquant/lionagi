# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""The sample data and the async helpers of ``lionagi.testing``."""

from __future__ import annotations

import pytest

from lionagi.testing import (
    AsyncTestHelpers,
    load_test_data,
)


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
