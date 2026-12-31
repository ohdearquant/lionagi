# Copyright (c) 2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""What a request shows of a tool's result, rendered on the message that holds it."""

import json
from dataclasses import dataclass
from typing import Any

from lionagi.libs.schema.minimal_yaml import minimal_yaml

from .action_response import ActionResponse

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


@dataclass(slots=True)
class _ResultItem:
    owner: ActionResponse | None
    content: Any
    revision: int
    dependencies: tuple | None
    value: Any

    @classmethod
    def collect(cls, response: ActionResponse, limit: int | None):
        content = response.content
        revision = getattr(content, "_render_revision", 0)
        if not hasattr(content, "function"):
            return cls(None, content, revision, None, content)
        output = content.output if limit is None else _shortened(content.output, limit)
        value = {"function": content.function, "arguments": content.arguments, "output": output}
        return cls(response, content, revision, None if limit is None else (limit,), value)

    def render(self) -> str:
        def dump():
            return minimal_yaml([self.value])

        if (
            self.owner is None
            or self.owner.content is not self.content
            or getattr(self.content, "_render_revision", 0) != self.revision
        ):
            return dump()
        return self.owner._render_cached("tool_result_item", dump, dependencies=self.dependencies)


def _sequence_text(items: list[_ResultItem], *, at_end: bool) -> str:
    # A list under a root mapping starts in the same column as a root list.
    # Only its LAST entry can emit an explicit document end (a |+ scalar).
    parts = [part for item in items if (part := item.render()) != "[]\n"]
    return "".join(
        part[:-4] if part.endswith("\n...\n") and not (at_end and i == len(parts) - 1) else part
        for i, part in enumerate(parts)
    )


@dataclass(slots=True)
class _ToolResultTail:
    items: list[_ResultItem]

    def block(self, use_cache: bool) -> str:
        if use_cache:
            body = _sequence_text(self.items, at_end=True)
            return ("ToolResults:\n" + body).strip() if body else "{}"
        return minimal_yaml({"ToolResults": [item.value for item in self.items]}).strip()

    def render_document(self, doc: dict) -> str:
        context = doc["Context"][:-1]
        # Let the writer position a scalar immediately after the user's own context.
        # If the same literal also occurs in the input, use the full document verbatim.
        marker = "__lionagi_tool_result_tail__"
        slot = f"\n- {marker}\n"
        text = minimal_yaml({**doc, "Context": [*context, marker]})
        first = text.find(slot)
        if first != -1 and first == text.rfind(slot):
            before, after = text[:first], text[first + len(slot) :]
            body = _sequence_text(self.items, at_end=not after)
            if body:
                return before + "\n" + body + after
        return minimal_yaml({**doc, "Context": [*context, *(item.value for item in self.items)]})
