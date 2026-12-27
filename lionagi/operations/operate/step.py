# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Step factory methods for creating configured Operative instances."""

from typing import TYPE_CHECKING, Literal

from lionagi.ln.types import Operable, Spec

from ..fields import (
    ACTION_REQUESTS_FIELD,
    ACTION_REQUIRED_FIELD,
    ACTION_RESPONSES_FIELD,
    REASON_FIELD,
)
from .operative import Operative

if TYPE_CHECKING:
    from pydantic import BaseModel


class Step:
    """Factory methods for creating pre-configured Operative instances (ReAct, QA, task execution)."""

    @staticmethod
    def request_operative(
        *,
        name: str | None = None,
        operative_name: str | None = None,  # backward compat
        adapter: Literal["pydantic"] = "pydantic",
        reason: bool = False,
        actions: bool = False,
        fields: dict[str, Spec] | None = None,
        field_models: list | None = None,  # backward compat
        max_retries: int = 3,
        auto_retry_parse: bool = True,
        base_type: type["BaseModel"] | None = None,
        **kwargs,
    ) -> Operative:
        """Build a request-phase Operative with optional reason/action fields. Returned model TYPE may be shared (process-wide cache) — do not mutate it."""
        from .._guards import reject_removed_kwargs

        reject_removed_kwargs(
            kwargs,
            {
                "inherit_base": "fields=/base_type=",
                "frozen": "",
                "parse_kwargs": "",
                "exclude_fields": "",
                "field_descriptions": "",
                "config_dict": "",
                "doc": "",
                "new_model_name": "",
                "parameter_fields": "",
                "request_params": "",
            },
            where="Step.request_operative",
        )

        name = name or operative_name

        if field_models and not fields:
            fields = {}
            for spec in field_models:
                if not isinstance(spec, Spec):
                    raise TypeError(f"Expected Spec, got {type(spec)}")
                if spec.name:
                    fields[spec.name] = spec

        fields_dict = {}

        if reason:
            fields_dict["reason"] = REASON_FIELD

        if actions:
            fields_dict["action_required"] = ACTION_REQUIRED_FIELD
            fields_dict["action_requests"] = ACTION_REQUESTS_FIELD
            fields_dict["action_responses"] = ACTION_RESPONSES_FIELD

        if fields:
            for field_name, spec in fields.items():
                if not spec.name:
                    spec = Spec(
                        spec.base_type,
                        name=field_name,
                        metadata=spec.metadata,
                    )
                fields_dict[spec.name] = spec

        all_fields = list(fields_dict.values())

        operable = Operable(
            tuple(all_fields),
            name=name or (base_type.__name__ if base_type else "Operative"),
        )

        # action_responses excluded from request schema; included in response schema
        request_exclude = {"action_responses"} if actions else set()

        return Operative(
            name=name,
            adapter=adapter,
            max_retries=max_retries,
            auto_retry_parse=auto_retry_parse,
            base_type=base_type,
            operable=operable,
            request_exclude=request_exclude,
        )

    @staticmethod
    def respond_operative(
        operative: Operative,
        additional_fields: dict[str, Spec] | None = None,
    ) -> Operative:
        """Extend an operative with optional additional response fields and materialize its response model; follows the same shared-model-type contract as request_operative() — never mutate it."""
        if additional_fields:
            existing_fields = list(operative.operable.__op_fields__)

            for field_name, spec in additional_fields.items():
                if not spec.name:
                    spec = Spec(
                        spec.base_type,
                        name=field_name,
                        metadata=spec.metadata,
                    )
                existing_fields.append(spec)

            new_operable = Operable(
                tuple(existing_fields),
                name=operative.name,
            )

            return Operative(
                name=operative.name,
                adapter=operative.adapter,
                max_retries=operative.max_retries,
                auto_retry_parse=operative.auto_retry_parse,
                base_type=operative.base_type,
                operable=new_operable,
                request_exclude=operative.request_exclude,
            )

        operative.create_response_model()
        return operative


__all__ = ("Step",)
