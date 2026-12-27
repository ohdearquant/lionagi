# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Pydantic fields and models from what a `Spec` and an `Operable` declare."""

from __future__ import annotations

import inspect
from collections.abc import Collection
from typing import TYPE_CHECKING, Any, cast

from pydantic import BaseModel, Field, field_validator
from pydantic import create_model as _create_model
from pydantic.fields import FieldInfo

from .._cache import BoundedLRUCache
from .._structural import _IdentityKey, _structural_key, _try_stable_cache_key
from .._utils import copy, is_pydantic_model_class
from ._sentinel import is_sentinel

if TYPE_CHECKING:
    from .operable import Operable
    from .spec import Spec

__all__ = ("create_field", "create_model", "create_validators")

_FIELD_PARAMS = frozenset(inspect.signature(Field).parameters) - {"kwargs"}

# Shared across identical constructions — callers must not mutate a returned model class.
# LIONAGI_OPERATIVE_MODEL_CACHE_SIZE=0 disables sharing entirely.
# Weakly, so the entry shares a model that something is using and never keeps one
# alive on its own. A declaration's callables are reachable from the model it built,
# so an entry holding the model strongly outlives every name they had.
_model_type_cache: BoundedLRUCache[Any, type[BaseModel]] = BoundedLRUCache(
    "LIONAGI_OPERATIVE_MODEL_CACHE_SIZE", 512, weak_values=True
)


def _model_type_cache_key(
    *,
    base_type: type[BaseModel] | None,
    model_name: str,
    declaration: object,
    doc: str | None,
) -> Any | None:
    """Build an identity-safe cache key, or opt out for mutable field metadata."""
    if base_type is None:
        return None

    declaration_key = _try_stable_cache_key(declaration)
    if declaration_key is None:
        return None
    return (
        "pydantic-model-v1",
        _IdentityKey(base_type),
        _structural_key(model_name),
        declaration_key,
        _structural_key(doc),
    )


def create_field(spec: Spec) -> FieldInfo:
    """The field a Spec declares; metadata pydantic does not know goes to the schema extra."""
    flags = {meta.key for meta in spec.metadata if meta.key in _MODIFIERS and meta.value}
    annotation = Any
    if not is_sentinel(spec.base_type):
        annotation = spec.base_type
        # A type that is already list[X] is not wrapped a second time.
        if "listable" in flags and getattr(annotation, "__origin__", None) is not list:
            annotation = list[annotation]
        if "nullable" in flags:
            annotation = annotation | None

    kwargs: dict[str, Any] = {}
    for meta in spec.metadata:
        if meta.key == "default":
            kwargs["default_factory" if callable(meta.value) else "default"] = meta.value
        elif meta.key == "validator" or meta.key in _MODIFIERS:
            continue
        elif meta.key in _FIELD_PARAMS:
            kwargs[meta.key] = meta.value
        elif not isinstance(meta.value, type):  # a type has no JSON schema form
            kwargs.setdefault("json_schema_extra", {})[meta.key] = meta.value
    if "nullable" in flags and not {"default", "default_factory"} & kwargs.keys():
        kwargs["default"] = None

    field = Field(**kwargs)
    field.annotation = annotation
    return field


_MODIFIERS = ("nullable", "listable")


def create_validators(spec: Spec) -> dict[str, Any]:
    """The after-validators a Spec declares, keyed by the names they prefer.

    A list gives one validator per position, which Pydantic runs in that order.
    """
    declared = spec.get("validator")
    if is_sentinel(declared):
        return {}
    name = spec.name if isinstance(spec.name, str) else "field"
    if isinstance(declared, list):
        return {
            f"{name}_validator_{index}": field_validator(name)(function)
            for index, function in enumerate(declared)
        }
    return {f"{name}_validator": field_validator(name)(declared)}


def create_model(
    op: Operable,
    model_name: str,
    include: Collection[str] | None = None,
    exclude: Collection[str] | None = None,
    base_type: type[BaseModel] | None = None,
    doc: str | None = None,
) -> type[BaseModel]:
    """The model of the fields an Operable declares, or of some of them."""
    specs = op.get_specs(include=include, exclude=exclude)
    for index, spec in enumerate(specs):
        if not isinstance(spec.name, str):
            raise ValueError(
                "Pydantic model fields require a string name; "
                f"unnamed or non-string Spec found at index {index}"
            )
    key = _model_type_cache_key(
        base_type=base_type,
        model_name=model_name,
        declaration=op if specs is op.__op_fields__ else specs,
        doc=doc,
    )

    def build() -> type[BaseModel]:
        return _build_model(model_name, specs, base_type, doc)

    model = build() if key is None else _model_type_cache.get_or_create(key, build)
    if not model.__pydantic_complete__:
        model.model_rebuild()
    return model


def _build_model(
    name: str, specs: tuple[Spec, ...], base_type: type[BaseModel] | None, doc: str | None
) -> type[BaseModel]:
    """Uncached: a FieldInfo and a validator can be mutable. A field of `base_type` wins over a Spec."""
    if base_type is not None and not is_pydantic_model_class(base_type):
        raise ValueError(f"base_type must be BaseModel subclass, got {base_type}")

    fields = {cast(str, spec.name): create_field(spec) for spec in specs}
    if base_type is not None:
        fields.update(copy(base_type.model_fields))

    namespace: dict[str, Any] = {}
    ordered: list[tuple[str, Any]] = []
    for spec in specs:
        validators = create_validators(spec)
        if isinstance(spec.get("validator"), list):
            ordered.extend(validators.items())
        else:
            namespace.update(validators)
    # A validator is a class attribute, so one placed on a taken name would replace a
    # field or an inherited member, an inherited validator included.
    taken = {*fields, *namespace, *dir(base_type or BaseModel)}
    for key, validator in ordered:
        while key in taken:
            key += "_"
        taken.add(key)
        namespace[key] = validator

    model = _create_model(
        name,
        __base__=base_type,
        __doc__=doc or None,
        __validators__=namespace or None,
        **{k: (v.annotation, v) for k, v in fields.items()},
    )
    model.model_rebuild()
    return model
