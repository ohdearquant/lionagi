# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Build Pydantic fields, validators and models from field declarations."""

from __future__ import annotations

import inspect
from collections.abc import Iterable, Mapping
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, create_model, field_validator
from pydantic.fields import FieldInfo

from lionagi.ln import copy, is_pydantic_model_class
from lionagi.ln.types import Meta

__all__ = ("build_field", "build_model_type", "build_validators", "field_annotation")

_FIELD_PARAMS = frozenset(inspect.signature(Field).parameters) - {"kwargs"}


def field_annotation(base_type: Any, *, listable: bool, nullable: bool) -> Any:
    """Apply the list and null modifiers to a declared type."""
    # A type that is already list[X] is not wrapped a second time.
    if listable and getattr(base_type, "__origin__", None) is not list:
        base_type = list[base_type]
    return base_type | None if nullable else base_type


def build_field(metadata: Iterable[Meta], annotation: Any, *, nullable: bool) -> FieldInfo:
    """Create a FieldInfo from declaration metadata; unknown keys go to the schema extra."""
    kwargs: dict[str, Any] = {}
    for meta in metadata:
        if meta.key == "default":
            kwargs["default_factory" if callable(meta.value) else "default"] = meta.value
        elif meta.key in {"validator", "nullable", "listable"}:
            continue
        elif meta.key in _FIELD_PARAMS:
            kwargs[meta.key] = meta.value
        elif not isinstance(meta.value, type):  # a type has no JSON schema form
            kwargs.setdefault("json_schema_extra", {})[meta.key] = meta.value

    if nullable and "default" not in kwargs and "default_factory" not in kwargs:
        kwargs["default"] = None

    field = Field(**kwargs)
    field.annotation = annotation
    return field


def build_validators(field_name: str, validator: Any) -> dict[str, Any]:
    """Create the after-validators one declaration asks for, keyed by the names they prefer.

    A list gives one validator per position, which Pydantic runs in that order.
    """
    if isinstance(validator, list):
        return {
            f"{field_name}_validator_{index}": field_validator(field_name)(function)
            for index, function in enumerate(validator)
        }
    return {f"{field_name}_validator": field_validator(field_name)(validator)}


def build_model_type(
    *,
    name: str | None = None,
    parameter_fields: dict[str, FieldInfo] | None = None,
    declared_fields: Mapping[str, FieldInfo] | None = None,
    base_type: type[BaseModel] | None = None,
    exclude_fields: list[str] | None = None,
    inherit_base: bool = True,
    config_dict: ConfigDict | dict | None = None,
    doc: str | None = None,
    frozen: bool = False,
    validators: Mapping[str, Any] | None = None,
    ordered_validators: Iterable[Mapping[str, Any]] = (),
) -> type[BaseModel]:
    """Create a model class; ``validators`` keep their keys, ``ordered_validators`` may move."""
    # Keep this low-level constructor uncached: FieldInfo/validator inputs can be mutable.
    # Field precedence (later wins): parameter_fields → base_type → declared_fields.
    if base_type is not None and not is_pydantic_model_class(base_type):
        raise ValueError(f"base_type must be BaseModel subclass, got {base_type}")

    exclude_fields = exclude_fields or []
    fields: dict[str, FieldInfo] = {}

    if parameter_fields:
        for fname, field_info in parameter_fields.items():
            if not isinstance(field_info, FieldInfo):
                raise ValueError(
                    f"parameter_fields must contain FieldInfo instances, "
                    f"got {type(field_info)} for field '{fname}'"
                )
        fields.update(copy(parameter_fields))

    if base_type is not None:
        base_fields = copy(base_type.model_fields)
        if exclude_fields:
            base_fields = {k: v for k, v in base_fields.items() if k not in exclude_fields}
        fields.update(base_fields)

    if declared_fields:
        fields.update(declared_fields)

    model_name = name
    if model_name is None and base_type is not None:
        class_name = getattr(base_type, "class_name", None)
        model_name = class_name() if callable(class_name) else (class_name or base_type.__name__)
    if model_name is None:
        model_name = "GeneratedModel"

    use_base = None
    if inherit_base and base_type is not None:
        if not any(f in exclude_fields for f in base_type.model_fields):
            use_base = base_type

    # A validator is a class attribute, so one placed on a taken name would replace a
    # field or an inherited member, an inherited validator included.
    namespace = dict(validators or {})
    taken = {*fields, *namespace, *dir(use_base or BaseModel)}
    for group in ordered_validators:
        for key, validator in group.items():
            while key in taken:
                key += "_"
            taken.add(key)
            namespace[key] = validator

    model = create_model(
        model_name,
        __base__=use_base,
        __config__=config_dict or None,
        __doc__=doc or None,
        __validators__=namespace or None,
        **{k: (v.annotation, v) for k, v in fields.items()},
    )
    if frozen:
        model.model_config["frozen"] = True
    return model
