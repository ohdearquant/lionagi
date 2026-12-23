# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Build a Pydantic model from field sources."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict
from pydantic.fields import FieldInfo

from lionagi.adapters.spec_adapters import _pydantic_model

from .field_model import FieldModel

__all__ = ("build_model_type",)


def build_model_type(
    *,
    name: str | None = None,
    parameter_fields: dict[str, FieldInfo] | None = None,
    field_models: list[FieldModel] | None = None,
    base_type: type[BaseModel] | None = None,
    exclude_fields: list[str] | None = None,
    field_descriptions: dict[str, str] | None = None,
    inherit_base: bool = True,
    config_dict: ConfigDict | dict | None = None,
    doc: str | None = None,
    frozen: bool = False,
    validators: dict | None = None,
) -> type[BaseModel]:
    """Translate field models for the Pydantic adapter's model constructor."""
    field_descriptions = field_descriptions or {}
    declared_fields: dict[str, FieldInfo] = {}
    validated: dict[str, FieldModel] = {}

    if field_models:
        fms = [field_models] if isinstance(field_models, FieldModel) else field_models
        for fm in fms:
            if not isinstance(fm, FieldModel):
                raise ValueError(f"field_models must contain FieldModel instances, got {type(fm)}")
        for fm in fms:
            if fm.name in field_descriptions:
                fm = fm.with_description(field_descriptions[fm.name])
            field = fm.create_field()
            field.annotation = fm.annotation
            declared_fields[fm.name] = field
            if fm.has_validator():
                validated[fm.name] = fm

    single: dict[str, Any] = dict(validators) if validators else {}
    ordered: list[dict[str, Any]] = []
    for fm in validated.values():
        built = fm.field_validator or {}
        if isinstance(fm._effective_validator(), list):
            ordered.append(built)
        else:
            single.update(built)

    return _pydantic_model.build_model_type(
        name=name,
        parameter_fields=parameter_fields,
        declared_fields=declared_fields,
        base_type=base_type,
        exclude_fields=exclude_fields,
        inherit_base=inherit_base,
        config_dict=config_dict,
        doc=doc,
        frozen=frozen,
        validators=single,
        ordered_validators=ordered,
    )
