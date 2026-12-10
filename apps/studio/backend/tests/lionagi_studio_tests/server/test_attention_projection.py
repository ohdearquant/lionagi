# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""The server's attention projection against the shared projection vectors."""

import json
from pathlib import Path

import pytest
from pydantic import TypeAdapter

from lionagi_studio.services._attention_projection import AttentionItem, project_attention

VECTORS = json.loads(
    (Path(__file__).resolve().parents[4] / "tests/fixtures/attention_projection.json").read_text(
        encoding="utf-8"
    )
)
ITEMS = TypeAdapter(list[AttentionItem])


# The server-only rows carry runs and invocations without a status. Studio's Attention queue
# renders the shared rows from the server's response.
@pytest.mark.parametrize(
    "case", [*VECTORS["shared"], *VECTORS["server_only"]], ids=lambda c: c["id"]
)
def test_attention_projection(case):
    sample = case["input"]
    active, discharged = project_attention(
        runs=sample.get("runs", []),
        invocations=sample.get("invocations", []),
        schedules=sample.get("schedules", []),
        gated_plays=sample.get("gated_plays", []),
        dispositions=sample.get("dispositions", {}),
        now_sec=VECTORS["now_sec"],
    )
    assert active == case["active"]
    assert discharged == case["discharged"]
    assert ITEMS.validate_python(active) == active
    assert ITEMS.validate_python(discharged) == discharged
