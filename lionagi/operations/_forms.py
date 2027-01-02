# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""The form of an answer: the class a model is asked for, and a text read into it."""

import json
import re
from collections.abc import Callable, Mapping
from typing import Annotated, Any, TypeVar

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    Field,
    PlainValidator,
    RootModel,
    ValidationError,
    WrapValidator,
    create_model,
    field_validator,
)

from lionagi.ln import (
    BoundedLRUCache,
    copy,
    extract_json,
    fuzzy_json,
    fuzzy_validate_mapping,
    is_pydantic_model_class,
    to_list,
)
from lionagi.ln.fuzzy import FuzzyMatchKeysParams
from lionagi.ln.types import Undefined
from lionagi.runtime.spec import field_keys, misspelled, none_read, read_keys, spec_name, words

from .fields import ActionRequestModel, ActionResponseModel, Reason
from .types import ExtractionError, ParseError, SchemaRejectedError

__all__ = (
    "MayReason",
    "acted_class",
    "declared",
    "filled",
    "form_class",
    "form_of",
    "in_form",
    "matching",
    "reader",
    "request_class",
    "response_class",
)

_M = TypeVar("_M", bound=BaseModel)

_SAID = re.compile(r"[A-Za-z_]\w*")  # a name OUT{} takes
_UNSAID = re.compile(r"\W+")
_CALLS = ("action_requests", "action_required")
_NO_CALL = (
    "no tool was called: a call is a command, such as <lact c1>name(argument=value)</lact>, and no field of the "
    "answer"
)


def _listed(value: Any) -> list[Any]:
    return to_list(value, dropna=True, flatten=True, unique=True)


class MayReason(BaseModel):
    """A reason that may be left out."""

    reason: Reason | None = None


class _Reasoned(BaseModel):
    reason: Reason = Field(description="why the answer is what it is")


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
    asked = (*((MayReason,) if reason else ()), *((_Actions,) if actions else ()), *added)
    return _class(f"{name}Request", base, asked)


def response_class(name: str, request: type[BaseModel], *, actions: bool) -> type[BaseModel]:
    """`request` with what is filled in once the model has answered."""
    return _class(f"{name}Response", request, (_Results,) if actions else ())


def form_class(
    name: str,
    base: type[BaseModel] | None,
    *,
    reason: bool = False,
    added: tuple[type[BaseModel], ...] = (),
) -> type[BaseModel] | None:
    """What a run asks its model for: `base` itself when nothing is asked for beside it. None when nothing is
    asked for at all."""
    beside = (*((_Reasoned,) if reason else ()), *added)
    if base is None and not beside:
        return None
    said = "answer" if base is None else spec_name(base)
    if not beside and _SAID.fullmatch(said):
        return base
    made = _class(f"{name}Answer", base, beside)
    said = _UNSAID.sub("_", said).strip("_") or "answer"
    made.__spec_name__ = f"_{said}" if said[0].isdigit() else said
    made.__doc__ = None if base is None else base.__doc__
    return made


def acted_class(name: str, form: type[BaseModel] | None) -> type[BaseModel]:
    """`form` with the calls that were made and their results."""
    return _class(f"{name}Response", form, (_Actions, _Results))


def filled(cls: type[_M], made: BaseModel | None, **more: Any) -> _M:
    """`made` as a `cls`, which has its fields and those in `more`. What validated it is not asked again."""
    of = {} if made is None else {name: getattr(made, name) for name in type(made).model_fields}
    given = of | more
    left = {name: info for name, info in cls.model_fields.items() if name not in given}
    given |= {name: info.get_default(call_default_factory=True) for name, info in left.items()}
    one = cls.model_construct(*((None,) if issubclass(cls, RootModel) else ()))
    fields = {name: given[name] for name in cls.model_fields}
    extra = None if made is None else made.__pydantic_extra__
    if extra:  # a key the class of `made` had no field for may be a field here
        extra = {name: value for name, value in extra.items() if name not in fields}
    was_set = set() if made is None else made.model_fields_set & {*fields, *(extra or ())}
    object.__setattr__(one, "__dict__", fields)
    object.__setattr__(one, "__pydantic_fields_set__", was_set | more.keys())
    if made is not None:
        object.__setattr__(one, "__pydantic_extra__", extra)
        object.__setattr__(one, "__pydantic_private__", made.__pydantic_private__)
    return one


def form_of(response_format: Any) -> tuple[type[BaseModel], Callable[[BaseModel], Any]]:
    """The class a model is asked for, and what makes the program's own value of an answer in it: an instance of the
    class it gave, or a dict with the keys it gave."""
    if isinstance(response_format, BaseModel):
        response_format = type(response_format)
    if not is_pydantic_model_class(response_format):
        return _keyed_class(response_format)
    form = form_class(response_format.__name__, response_format)
    if form is response_format:
        return form, lambda value: value
    return form, lambda value: filled(response_format, value)


def _keyed_class(keys: Any) -> tuple[type[BaseModel], Callable[[BaseModel], dict[str, Any]]]:
    """A class with these keys, each of any value, and what makes a dict of an answer in it or in a class made of it.
    With a dict, what it has under a key says what belongs there."""
    says = keys if isinstance(keys, Mapping) else dict.fromkeys(keys)
    fields, names = {}, {}
    for n, key in enumerate(says):
        says_what = None if says[key] is None else str(says[key])
        if _may_name_a_field(key := str(key)):
            fields[key] = (Any, Field(None, description=says_what))
        else:
            fields[f"field_{n}"] = (Any, Field(None, alias=key, description=says_what))
            names[f"field_{n}"] = key
    made = create_model("Answer", **fields)
    return made, lambda value: {
        names.get(name, name): getattr(value, name) for name in type(value).model_fields
    }


def _may_name_a_field(key: str) -> bool:
    taken = hasattr(BaseModel, key) or key.startswith(("_", "model_", "field_"))
    return key.isidentifier() and not taken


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


# --- an answer read into a form


def matching(
    *, similarity_algo: Any = None, similarity_threshold: float | None = None, **settings: Any
) -> FuzzyMatchKeysParams:
    """How the keys of an answer are matched to the fields of its form. A key is a field's when the two differ in
    case and separators only: `is_invalid` is very like `is_valid` and says the opposite, and a model that wrote
    it in place of the field is asked again. A program that names an algorithm or a threshold has keys matched by
    likeness."""
    if similarity_algo is None and similarity_threshold is None:
        return FuzzyMatchKeysParams(similarity_algo=_same_words, **settings)
    return FuzzyMatchKeysParams(
        similarity_algo=similarity_algo or "jaro_winkler",
        similarity_threshold=0.85 if similarity_threshold is None else similarity_threshold,
        **settings,
    )


def _same_words(one: str, other: str) -> float:
    return float(words(one) == words(other))


def _values_in(text: str, form: Any) -> list[Any]:
    """The values written as JSON in `text`. A list is the values in it, unless the form is a class that may be one."""
    if _is_root(form):
        for load in (json.loads, fuzzy_json):  # the second reads no plain value, such as a number
            try:
                return [load(text)]
            except (TypeError, ValueError):
                pass
        return extract_json(text, fuzzy_parse=True, return_one_if_single=False)
    found = extract_json(text, fuzzy_parse=True, return_one_if_single=False)
    return to_list(found, flatten=True) if found else []


def _is_root(form: Any) -> bool:
    return is_pydantic_model_class(form) and issubclass(form, RootModel)


def _the_one(values: list[Any], read: Callable[[Any], Any], valid: Callable[[Any], Any]) -> Any:
    """What is `read` from the value that is `valid`. An example that does not fit may stand beside the answer. Of two
    answers that differ neither is taken: the other would be lost without a word."""
    if len(values) == 1:
        return read(values[0])
    fit, said, why = [], [], None
    for value in values:
        try:
            one = valid(got := read(value))
        except ValueError as e:
            why = why or e
            continue
        if one not in fit:
            fit.append(one)
            said.append(got)
    if len(fit) > 1:
        raise ExtractionError(f"the text holds {len(fit)} answers where one is wanted")
    if not fit:
        raise why
    return said[0]


def _unwrapped(value: Any, form: type[BaseModel]) -> Any:
    """`value` without the name of the output, which some models write around its fields."""
    if not isinstance(value, dict) or len(value) != 1:
        return value
    ((key, inner),) = value.items()
    root = _is_root(form)
    if not isinstance(key, str) or words(key) not in (words(spec_name(form)), root and "root"):
        return value
    if root:
        inner = _unwrapped(inner, form)
        for one in (inner, value):  # of a mapping the key may be one of its own: {"root": 1}
            try:
                form.model_validate(one)
            except ValidationError:
                continue
            return one
        return inner
    own = {*form.model_fields, *(str(one[0]) for one in field_keys(form).values())}
    return value if words(key) in map(words, own) else inner


def in_form(text: str, form: Any, params: FuzzyMatchKeysParams | dict | None = None) -> Any:
    """What `text` holds, as an instance of the class `form` or, with keys for a form, as a dict. A `ParseError` says
    why it holds none."""
    a_class = is_pydantic_model_class(form)

    def read(value: Any) -> Any:
        return _read_fields(_unwrapped(value, form) if a_class else value, form, params)

    try:
        found = _the_one(
            _values_in(text, form) or [None],
            read,
            form.model_validate if a_class else lambda one: one,
        )
        return form.model_validate(found) if a_class else found
    except ParseError:
        raise
    except ValidationError as e:  # there was JSON, and the class refuses what it says
        raise SchemaRejectedError(f"Failed to parse text: {e}", validation_error=e) from e
    except Exception as e:
        raise ExtractionError(f"Failed to parse text: {e}") from e


def _read_fields(
    reply: Any, response_format: Any, params: FuzzyMatchKeysParams | dict | bool | None
) -> Any:
    """`reply` under the names of the fields its keys are matched to, as `params` say. Without `params` it stays as
    it is."""
    if isinstance(params, dict):
        params = matching(**params)
    elif params and not isinstance(params, FuzzyMatchKeysParams):
        params = matching(handle_unmatched="force")
    if not params or _is_root(response_format):
        return reply
    if not isinstance(reply, dict | None):
        kind = type(reply).__name__
        raise SchemaRejectedError(
            f"the JSON holds {kind} where an object with the fields is wanted"
        )
    by_words = params.similarity_algo is _same_words and params.fuzzy_match
    a_class = is_pydantic_model_class(response_format)
    if by_words and isinstance(reply, dict):
        if not a_class:
            keys = list(map(str, _keys(response_format)))
            why = misspelled(reply, keys)
            if reply and not why and {*map(words, map(str, reply))}.isdisjoint(map(words, keys)):
                why = none_read(reply, keys)
            if why:
                raise SchemaRejectedError(why)
        if a_class:
            try:
                keys = read_keys(response_format, reply)
            except ValueError as e:
                raise SchemaRejectedError(str(e)) from None
            reply = {keys[key]: value for key, value in reply.items()}
    if a_class and any(i.validation_alias for i in response_format.model_fields.values()):
        return reply  # the class reads other keys than the names of its fields
    found = _by_field(reply, response_format, params.to_dict())
    if (
        a_class and by_words and params.handle_unmatched == "force"
    ):  # the class says what becomes of the rest
        found |= {k: v for k, v in reply.items() if k not in response_format.model_fields}
    return found


def _keys(response_format: Any) -> Any:
    return response_format.model_fields if isinstance(response_format, type) else response_format


def _by_field(reply: Any, response_format: Any, params: dict[str, Any]) -> dict[str, Any]:
    """The reply under the names of the fields it is matched to.

    A field that a reply leaves out keeps the default its model declares. It is given `fill_value` when it
    has no default, when a value to fill with was named, and when the reply has none of the fields.
    """
    keys = _keys(response_format)
    if not is_pydantic_model_class(response_format) or params.get("fill_value") is not None:
        return fuzzy_validate_mapping(reply, keys, **params)
    found = fuzzy_validate_mapping(reply, keys, **{**params, "fill_value": Undefined})
    left_out = [name for name, value in found.items() if value is Undefined]
    for name in left_out:
        if keys[name].is_required() or len(left_out) == len(keys):
            found[name] = None
        else:
            del found[name]
    return found


def reader(
    form: type[BaseModel],
    wanted: Any = None,
    params: FuzzyMatchKeysParams | dict | None = None,
    *,
    commands: bool = False,
) -> Callable[[str], Any]:
    """What finds the answer in a text that is not in the command language. It gives None for a text without JSON,
    and a `ValueError` says what is wrong with one that has it. The keys of the JSON are matched to those of `wanted`
    when that is a dict, and else to the fields of the form, as `params` say. With `commands` a call written as a field
    of the answer, as 1.x asked for it, is an error that says how one is made."""
    keys = wanted if isinstance(wanted, Mapping) else form

    def one(value: Any) -> Any:
        found = _unwrapped(value, form)
        if commands and isinstance(found, dict):
            calls = [found.pop(name, None) for name in _CALLS if name not in form.model_fields]
            if any(calls):
                raise ValueError(_NO_CALL)
        return _read_fields(found, keys, params)

    def read(text: str) -> Any:
        values = _values_in(text, form)
        return _the_one(values, one, form.model_validate) if values else None

    return read
