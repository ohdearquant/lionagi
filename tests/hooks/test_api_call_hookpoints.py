# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""The metrics line of the built-in API call hook."""

from __future__ import annotations


async def test_log_api_metrics_reports_actual_token_counts(caplog):
    """Logs the real input/output token counts, not a None ``total``."""
    import logging

    from lionagi.hooks.builtins import log_api_metrics

    with caplog.at_level(logging.INFO):
        await log_api_metrics(
            model="gpt-4.1-mini",
            provider="openai",
            tokens={"input_tokens": 5, "output_tokens": 3},
            latency_ms=12.0,
        )
    msg = caplog.records[-1].getMessage()
    assert "input_tokens=5" in msg
    assert "output_tokens=3" in msg
    assert "tokens=None" not in msg  # pre-fix leaked exactly this
