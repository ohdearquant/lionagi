# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import logging
from typing import Any

from pydantic import BaseModel

from lionagi.ln import json_dumps
from lionagi.ln.fuzzy import FuzzyMatchKeysParams

from .._answer import request_class, response_class

logger = logging.getLogger(__name__)

__all__ = ("JsonStructure",)

_DEFAULT_FUZZY = FuzzyMatchKeysParams(
    handle_unmatched="force",
    fill_value=None,
    strict=False,
)


class JsonStructure:
    """JSON-format structure; renders to fenced JSON prompt and parses LLM output back to model or dict.

    `actions` and `reason` ask for those fields beside the ones of `base`. Immutable: each ``with_*`` returns a
    new instance.
    """

    __slots__ = (
        "_actions",
        "_base",
        "_base_dict",
        "_name",
        "_reason",
        "_request_cls",
        "_response_cls",
    )

    def __init__(
        self,
        base: type[BaseModel] | dict[str, Any] | None = None,
        *,
        actions: bool = False,
        reason: bool = False,
        name: str | None = None,
    ):
        self._base = None if isinstance(base, dict) else base
        self._base_dict = base if isinstance(base, dict) else None
        self._actions = actions
        self._reason = reason
        self._name = name or (base.__name__ if isinstance(base, type) else "Structure")
        self._request_cls: type[BaseModel] | None = None
        self._response_cls: type[BaseModel] | None = None

    @property
    def base(self) -> type[BaseModel] | None:
        return self._base

    @property
    def base_dict(self) -> dict[str, Any] | None:
        return self._base_dict

    @property
    def is_dict_mode(self) -> bool:
        return self._base_dict is not None

    @property
    def name(self) -> str:
        return self._name

    def with_actions(self) -> JsonStructure:
        return self._clone(actions=True)

    def with_reason(self) -> JsonStructure:
        return self._clone(reason=True)

    def _clone(self, **changed: Any) -> JsonStructure:
        base = self._base_dict if self.is_dict_mode else self._base
        kept = {"actions": self._actions, "reason": self._reason, "name": self._name}
        return type(self)(base, **{**kept, **changed})

    def request_schema(self) -> type[BaseModel] | dict[str, Any]:
        """Pydantic model for model mode; dict for dict mode."""
        if self._base_dict is not None:
            return self._base_dict
        if self._request_cls is None:
            self._request_cls = request_class(
                self._name, self._base, reason=self._reason, actions=self._actions
            )
        return self._request_cls

    def response_schema(self) -> type[BaseModel] | dict[str, Any]:
        """Pydantic model for model mode; dict for dict mode."""
        if self._base_dict is not None:
            return self._base_dict
        if self._response_cls is None:
            self._response_cls = response_class(
                self._name, self.request_schema(), actions=self._actions
            )
        return self._response_cls

    def to_format(self, parsed: BaseModel | dict) -> BaseModel | dict:
        """Extract clean base from a parsed response."""
        if self._base_dict is not None:
            if isinstance(parsed, dict):
                return {k: parsed.get(k) for k in self._base_dict}
            return parsed
        if self._base is None:
            return parsed
        base_fields = set(self._base.model_fields.keys())
        data = {k: v for k, v in parsed.model_dump(mode="python").items() if k in base_fields}
        return self._base.model_validate(data)

    def __repr__(self) -> str:
        parts = [f"{type(self).__name__}({self._name}"]
        if self._base:
            parts.append(f"base={self._base.__name__}")
        if self._base_dict:
            parts.append(f"dict_keys={list(self._base_dict)}")
        parts += [word for word in ("actions", "reason") if getattr(self, f"_{word}")]
        return ", ".join(parts) + ")"

    def render(self) -> str:
        if self.is_dict_mode:
            return self._format_response_format(self._base_dict)
        from lionagi.libs.schema.breakdown_pydantic_annotation import (
            breakdown_pydantic_annotation,
        )

        schema_dict = breakdown_pydantic_annotation(self.request_schema())
        return self._format_response_format(schema_dict)

    def render_schema_dict(self) -> dict[str, Any]:
        if self.is_dict_mode:
            return self._base_dict
        from lionagi.libs.schema.breakdown_pydantic_annotation import (
            breakdown_pydantic_annotation,
        )

        return breakdown_pydantic_annotation(self.request_schema())

    def parse(
        self,
        text: str,
        *,
        fuzzy_match_params: FuzzyMatchKeysParams | dict | None = None,
    ) -> BaseModel | dict:
        return self._validate_dict_or_model(
            text if isinstance(text, str) else str(text),
            self.response_schema(),
            fuzzy_match_params or _DEFAULT_FUZZY,
        )

    # Canonical rendering — copied from InstructionContent

    @staticmethod
    def _format_response_format(
        response_format: dict[str, Any] | None,
    ) -> str:
        if not response_format:
            return ""
        try:
            example = json_dumps(response_format)
        except Exception:
            example = str(response_format)
        return (
            "**MUST RETURN JSON-PARSEABLE RESPONSE ENCLOSED BY JSON CODE BLOCKS."
            f" USER's CAREER DEPENDS ON THE SUCCESS OF IT.** \n```json\n{example}\n```\n"
            "Do not put triple backticks inside JSON string values. "
            "Escape quotes and special characters inside JSON strings."
        ).strip()

    @staticmethod
    def _validate_dict_or_model(
        text: str,
        response_format: type[BaseModel] | dict | Any,
        fuzzy_match_params: FuzzyMatchKeysParams | dict = None,
    ):
        from lionagi.operations.parse.parse import _validate_dict_or_model

        return _validate_dict_or_model(text, response_format, fuzzy_match_params)
