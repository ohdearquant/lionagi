# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""``ScriptModel`` — parsed, matchable test fixture: positional + ``when:`` conditional response entries."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Annotated, Any

from pydantic import BaseModel, Field, PrivateAttr

from ._types import ResponseEntry, WhenMatcher, _last_user_message, _tool_names


def _asks(entry: ResponseEntry) -> bool:
    return entry.when is not None and not entry.when.is_empty()


class ScriptModel(BaseModel):
    """Parsed test script — load via ``from_json``, ``from_responses``, or ``coerce``."""

    model_config = {"extra": "forbid"}

    version: int = 1
    mode: str = Field(default="auto", pattern="^(auto|positional|when_only)$")
    responses: list[Annotated[ResponseEntry, Field(discriminator="type")]] = []

    # ── runtime cursors — PrivateAttr so they don't appear in model_dump
    _cursor: int = PrivateAttr(default=0)
    _served_by_when: list[int] = PrivateAttr(default_factory=list)

    # ─────────────────────────────── factories ────────────────────────────

    @classmethod
    def coerce(cls, source: Any) -> ScriptModel:
        """Best-effort load from a ScriptModel, str/Path (file), dict (script shape), or
        list (raw responses)."""
        if isinstance(source, cls):
            return source.model_copy(deep=True)
        if isinstance(source, str | Path):
            return cls.from_json(source)
        if isinstance(source, list):
            return cls.from_responses(source)
        if isinstance(source, dict):
            return cls.model_validate(source)
        raise TypeError(
            f"cannot coerce {type(source).__name__} to ScriptModel; "
            "pass a path, dict, list, or ScriptModel instance"
        )

    @classmethod
    def from_json(cls, path: str | Path) -> ScriptModel:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return cls.model_validate(data or {})

    @classmethod
    def from_responses(
        cls, responses: list[dict[str, Any] | ResponseEntry], **kwargs: Any
    ) -> ScriptModel:
        """Build from a flat list of response dicts (no version/mode wrapping)."""
        return cls.model_validate({"responses": responses, **kwargs})

    # ─────────────────────────────── matching ─────────────────────────────

    def next(self, payload: dict[str, Any], call_index: int) -> tuple[ResponseEntry, str]:
        """The answer to a request and why it is that one: the first entry not given yet whose ``when``
        holds, or else the next one without a ``when``. In the mode ``positional`` no entry with a
        ``when`` is given, and in ``when_only`` no other."""
        if self.mode != "positional":
            for i, entry in enumerate(self.responses):
                if not _asks(entry) or i in self._served_by_when:
                    continue
                if why := self._matches(entry.when, payload, call_index):
                    self._served_by_when.append(i)
                    return entry, why

        if self.mode == "when_only":
            raise ScriptExhaustedError(
                f"no when: matcher matched call_index={call_index}; "
                f"payload last user message={_last_user_message(payload)!r}"
            )

        while self._cursor < len(self.responses):
            entry = self.responses[self._cursor]
            self._cursor += 1
            if not _asks(entry):
                return entry, "positional"

        positional_count = sum(not _asks(e) for e in self.responses)
        raise ScriptExhaustedError(
            f"script exhausted at call_index={call_index}; "
            f"only {positional_count} positional entries available; "
            f"payload last user message={_last_user_message(payload)!r}"
        )

    @staticmethod
    def _matches(when: WhenMatcher, payload: dict[str, Any], call_index: int) -> str | None:
        """The first condition set, when every one that is set holds."""
        said = _last_user_message(payload) or ""
        holds = {
            "prompt_contains": lambda text: text.lower() in said.lower(),
            "prompt_regex": lambda pattern: re.search(pattern, said),
            "has_tool": lambda name: name in _tool_names(payload),
            "call_index": lambda index: index == call_index,
            "after_calls": lambda count: count <= call_index,
        }
        given = [(k, v) for k in holds if (v := getattr(when, k)) is not None]
        if not all(holds[k](v) for k, v in given):
            return None
        name, value = given[0]
        return f"when:{name}:{value!r}"

    # ─────────────────────────────── inspection ───────────────────────────

    @property
    def cursor(self) -> int:
        return self._cursor

    @property
    def exhausted(self) -> bool:
        if self.mode == "when_only":
            return len(self._served_by_when) == sum(map(_asks, self.responses))
        return all(map(_asks, self.responses[self._cursor :]))

    def reset(self) -> None:
        self._cursor = 0
        self._served_by_when = []


class ScriptExhaustedError(RuntimeError):
    """Raised when no response is available for a call — extend the script or add a ``when:`` entry."""


__all__ = ("ScriptExhaustedError", "ScriptModel")
