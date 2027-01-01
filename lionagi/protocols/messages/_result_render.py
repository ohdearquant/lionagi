# Copyright (c) 2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""What a request shows of a long value: its beginning and its end."""

import json
from typing import Any

_WHOLE = ("success", "error")  # whether the call worked and why not is never cut


def _shortened(output: Any, limit: int) -> Any:
    """`output` with no more than `limit` characters of a text, or of each value of a mapping. A longer one
    keeps its beginning and its end, and says how long it is. What is neither is not cut."""
    if isinstance(output, str):
        return _cut(output, limit)
    if not isinstance(output, dict):
        return output
    return {
        key: value if key in _WHOLE else _cut_value(value, limit) for key, value in output.items()
    }


def _cut_value(value: Any, limit: int) -> Any:
    if isinstance(value, str):
        return _cut(value, limit)
    try:
        text = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    except (
        TypeError,
        ValueError,
    ):  # it is shown as YAML, and what JSON does not hold is not measured
        return value
    label = "[JSON preview]\n"
    return value if len(text) <= limit else label + _cut(text, limit - len(label))


def _cut(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    said = f"\n[... the middle is left out: this has {len(text):,} characters in all ...]\n"
    kept = limit - len(said)
    head = 3 * kept // 4
    return text[:head] + said + text[head - kept :]
