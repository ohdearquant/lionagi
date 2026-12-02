# Copyright (c) 2026, HaiyangLi
# SPDX-License-Identifier: Apache-2.0
"""Identifier-only placeholders shared by workflow and playbook prompts."""

from __future__ import annotations

import re
from collections.abc import Mapping

from lionhub.orchestration.spec_limits import MAX_SPEC_PROMPT_CHARS

_PLACEHOLDER = re.compile(r"\{([a-zA-Z_][a-zA-Z0-9_]*)\}")


def _placeholder_names(template: str) -> set[str]:
    return set(_PLACEHOLDER.findall(template))


def _render_prompt(template: str, values: Mapping[str, str]) -> str:
    """Replace known identifiers in one pass without rescanning inserted data."""
    chunks: list[str] = []
    length = 0
    offset = 0
    for match in _PLACEHOLDER.finditer(template):
        value = values.get(match[1], match[0])
        length += match.start() - offset + len(value)
        if length > MAX_SPEC_PROMPT_CHARS:
            raise ValueError(
                f"assembled prompt exceeds maximum length of {MAX_SPEC_PROMPT_CHARS} characters"
            )
        chunks.extend((template[offset : match.start()], value))
        offset = match.end()
    if length + len(template) - offset > MAX_SPEC_PROMPT_CHARS:
        raise ValueError(
            f"assembled prompt exceeds maximum length of {MAX_SPEC_PROMPT_CHARS} characters"
        )
    chunks.append(template[offset:])
    return "".join(chunks)
