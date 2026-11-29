# Copyright (c) 2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Request-local assembly of YAML list entries rendered on their source messages."""

from dataclasses import dataclass
from typing import Any

from lionagi.libs.schema.minimal_yaml import minimal_yaml

from ._result_projection import _ProjectionSession
from .action_response import ActionResponse


@dataclass(slots=True)
class _ResultItem:
    owner: ActionResponse | None
    content: Any
    revision: int
    dependencies: tuple | None
    value: Any

    @classmethod
    def collect(cls, response: ActionResponse, projection: _ProjectionSession | None):
        content = response.content
        revision = getattr(content, "_render_revision", 0)
        if not hasattr(content, "function"):
            return cls(None, content, revision, None, content)
        owner = response
        output = content.output
        dependencies = None
        if projection is not None:
            result = projection.project(response)
            output = result.output
            source = projection.source(response)
            # A borrowed authority can hold an earlier snapshot even of this same object.
            # Keep its bytes, and those of any proxy, within the request that selected them.
            if projection._borrows_sources or source.original is not response:
                owner = None
            dependencies = (
                projection.max_chars,
                source.index,
                tuple(b.retained for b in result.bodies),
            )
        value = {"function": content.function, "arguments": content.arguments, "output": output}
        return cls(owner, content, revision, dependencies, value)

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
    # PyYAML's block sequence under a root mapping starts in the same column as a root
    # sequence. Only its LAST entry can emit an explicit document end (a |+ scalar).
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
        # Let the normal dumper position a scalar immediately after the user's own context.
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
