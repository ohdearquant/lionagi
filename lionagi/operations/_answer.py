# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""The class of an answer: the form a program names, and the fields asked for beside it."""

from typing import Annotated, Any

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    Field,
    PlainValidator,
    WrapValidator,
    create_model,
    field_validator,
)

from lionagi.ln import BoundedLRUCache, copy, is_pydantic_model_class, to_list
from lionagi.ln._to_list import _dedupe_operation_fields

from .fields import ActionRequestModel, ActionResponseModel, Reason

__all__ = ("declared", "request_class", "response_class")


def _listed(value: Any) -> list[Any]:
    return _dedupe_operation_fields(to_list(value, dropna=True, flatten=True))


class _Reason(BaseModel):
    reason: Reason | None = None


class _Actions(BaseModel):
    action_required: bool | None = Field(
        None,
        description=(
            "Whether this step strictly requires performing actions. "
            "If true, the requests in `action_requests` must be fulfilled, "
            "assuming `tool_schemas` are available. "
            "If false or no `tool_schemas` exist, actions are optional."
        ),
    )
    action_requests: list[ActionRequestModel] | None = Field(
        None,
        description=(
            "List of actions to be executed when `action_required` is true. "
            "Each action must align with the available `tool_schemas`. "
            "Leave empty if no actions are needed."
        ),
    )

    @field_validator("action_required")
    @classmethod
    def _read_required(cls, value: Any) -> bool:
        return bool(value)

    @field_validator("action_requests")
    @classmethod
    def _read_requests(cls, value: Any) -> list[Any]:
        return _listed(value)


class _Results(BaseModel):
    action_responses: list[ActionResponseModel] | None = None

    @field_validator("action_responses")
    @classmethod
    def _read_results(cls, value: Any) -> list[Any]:
        return _listed(value)


# One class for the same form and the same fields, so a caller must not change the one it is given. It is held
# weakly and leaves with its last user. A size of 0 makes a new one each time.
_classes: BoundedLRUCache[Any, type[BaseModel]] = BoundedLRUCache(
    "LIONAGI_OPERATIVE_MODEL_CACHE_SIZE", 512, weak_values=True
)

_VALIDATORS = {
    "before": BeforeValidator,
    "after": AfterValidator,
    "wrap": WrapValidator,
    "plain": PlainValidator,
}
# what a class may have for all of its fields together: it would not run on an answer that only takes the fields
_OF_THE_CLASS = {
    "model_validators": "a model_validator",
    "root_validators": "a root_validator",
    "validators": "a validator of pydantic 1",
    "field_serializers": "a field_serializer",
    "model_serializers": "a model_serializer",
    "computed_fields": "a computed_field",
}


def declared(field_models: Any) -> tuple[type[BaseModel], ...]:
    """The classes given as `field_models`. A `TypeError` says what is wrong with one that cannot be used."""
    given = [field_models] if isinstance(field_models, type) else list(field_models or ())
    for one in given:
        if not is_pydantic_model_class(one):
            raise TypeError(
                f"field_models takes pydantic classes and adds their fields to the answer, got {one!r}. Write "
                "`class Mood(BaseModel): mood: str` and give [Mood]"
            )
        for kind, name in _OF_THE_CLASS.items():
            if getattr(one.__pydantic_decorators__, kind):
                raise TypeError(
                    f"{one.__name__} in field_models has {name}, and only the fields of a class and their "
                    "field_validators are added to the answer. Give a class with it as response_format"
                )
    return tuple(given)


def request_class(
    name: str,
    base: type[BaseModel] | None,
    *,
    reason: bool = False,
    actions: bool = False,
    added: tuple[type[BaseModel], ...] = (),
) -> type[BaseModel]:
    """`base` with what a model is asked for beside it."""
    asked = (*((_Reason,) if reason else ()), *((_Actions,) if actions else ()), *added)
    return _class(f"{name}Request", base, asked)


def response_class(name: str, request: type[BaseModel], *, actions: bool) -> type[BaseModel]:
    """`request` with what is filled in once the model has answered."""
    return _class(f"{name}Response", request, (_Results,) if actions else ())


def _class(
    name: str, base: type[BaseModel] | None, added: tuple[type[BaseModel], ...]
) -> type[BaseModel]:
    # The name is the title of the schema a model is shown.
    return _classes.get_or_create((name, base, *added), lambda: _made(name, base, added))


def _made(
    name: str, base: type[BaseModel] | None, added: tuple[type[BaseModel], ...]
) -> type[BaseModel]:
    """A field of `base` stays as it is there, and so do its settings. Of two added classes with one field the
    later says what the field is."""
    own = base.model_fields if base else {}
    fields = {}
    for one in added:
        one.model_rebuild()
        fields |= {field: _taken(one, field) for field in one.model_fields if field not in own}
    # The example a model is shown is read off the annotations of the class itself, so it declares them all.
    fields |= {field: (info.annotation, copy(info, deep=False)) for field, info in own.items()}
    return create_model(name, __base__=base, **fields)


def _taken(owner: type[BaseModel], name: str) -> Any:
    """A field of `owner` for another class, with the validators `owner` has for it."""
    field = owner.model_fields[name]
    parts: list[Any] = [field]
    extra = field.json_schema_extra
    if not callable(extra):
        parts.append(Field(json_schema_extra={"name": name, **(extra or {})}))
    for one in owner.__pydantic_decorators__.field_validators.values():
        if name in one.info.fields or "*" in one.info.fields:
            parts.append(_VALIDATORS[one.info.mode](one.func))
    return Annotated[(field.annotation, *parts)]
