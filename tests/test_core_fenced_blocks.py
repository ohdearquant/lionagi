# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""The core fence extractor preserves the captured LNDL rules."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from lionagi.libs.schema.extract_code_block import extract_fenced_blocks
from lionagi.operations.parse.parse import _extract_lndl

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]
CORPUS = json.loads(
    (Path(__file__).parent / "fixtures" / "fenced_blocks.json").read_text(encoding="utf-8")
)["cases"]
BY_ID = {case["id"]: case for case in CORPUS}


@pytest.mark.parametrize("case", CORPUS, ids=[case["id"] for case in CORPUS])
def test_base_corpus(case):
    assert extract_fenced_blocks(case["text"], "lndl") == case["blocks"]


def test_argument_language_is_case_insensitive():
    case = BY_ID["fence-argument-language-case-control"]
    assert case["blocks"]
    assert extract_fenced_blocks(case["text"], "LNDL") == case["blocks"]
    assert extract_fenced_blocks(case["text"], "LnDl") == case["blocks"]


def test_another_language_uses_the_same_fences():
    case = BY_ID["fence-generic-python-language-control"]
    assert case["blocks"] == []
    assert extract_fenced_blocks(case["text"], "pYtHoN") == ['print("hello")\n']
    assert extract_fenced_blocks(case["text"], "lndl") == []


@pytest.mark.parametrize(
    "case_id",
    [
        "fence-multiple-block-source-order",
        "fence-plain-reply-no-block",
        "fence-empty-block",
        "fence-whitespace-input",
    ],
    ids=["source-order", "no-block", "empty-block", "unchanged-whitespace"],
)
def test_parse_joins_blocks_or_returns_the_unchanged_reply(case_id):
    case = BY_ID[case_id]
    expected = "\n\n".join(case["blocks"]) if case["blocks"] else case["text"]
    assert _extract_lndl(case["text"], None) == expected
