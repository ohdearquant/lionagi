from __future__ import annotations

import contextlib
import dataclasses
import json
from collections.abc import Callable, Iterable, Mapping, Sequence
from enum import Enum as _Enum
from functools import partial
from typing import Any, Literal

from .._json_load import JSONDecodeError, _too_deep_at, json_loads
from ._fuzzy_json import fuzzy_json

# Matched by name, so that pydantic is not imported for it
_UNDEFINED = {"Undefined", "UndefinedType", "PydanticUndefined", "PydanticUndefinedType"}


def _is_enum(obj: Any) -> bool:
    return isinstance(obj, type) and issubclass(obj, _Enum)


def _enum_class_to_dict(enum_cls: type[_Enum], use_enum_values: bool) -> dict[str, Any]:
    return {k: v.value if use_enum_values else v for k, v in enum_cls.__members__.items()}


def _parse_str(
    s: str,
    *,
    fuzzy_parse: bool,
    str_type: Literal["json", "xml"] | None,
    parser: Callable[[str], Any] | None,
    **kwargs: Any,
) -> Any:
    if parser is not None:
        return parser(s, **kwargs)

    if str_type == "xml":
        import xmltodict

        return xmltodict.parse(s, **kwargs)

    if fuzzy_parse:
        return fuzzy_json(s, **kwargs)
    if not kwargs:
        return json_loads(s)
    # Decoder options (``cls``, ``parse_float`` and the rest) are the caller's, so the standard
    # parser takes them, behind the same nesting bound ``json_loads`` applies.
    deep = _too_deep_at(s)
    if deep is not None:
        raise JSONDecodeError("array and object recursion depth exceeded", s, deep)
    return json.loads(s, **kwargs)


def _object_to_mapping_like(
    obj: Any,
    *,
    prioritize_model_dump: bool = True,
    **kwargs: Any,
) -> Mapping | dict | Any:
    if prioritize_model_dump and hasattr(obj, "model_dump"):
        return obj.model_dump(**kwargs)

    for name in ("to_dict", "dict", "to_json", "json", "model_dump"):
        if hasattr(obj, name):
            res = getattr(obj, name)(**kwargs)
            return json_loads(res) if isinstance(res, str) else res

    if dataclasses.is_dataclass(obj):
        return dataclasses.asdict(obj)

    if hasattr(obj, "__dict__"):
        return obj.__dict__

    return dict(obj)


def _walked(obj: Any, depth: int, convert: Callable[[Any], Any] | None, enum_values: bool) -> Any:
    """`obj` with what is in it walked `depth` levels down. An object of another class is what `convert` makes of it.

    A string in it is a value and not serialized data, so it is left as it is."""
    t = type(obj)
    if depth <= 0 or t is str:
        return obj

    def inside(value: Any) -> Any:
        return _walked(value, depth - 1, convert, enum_values)

    if isinstance(obj, Mapping):
        return {k: inside(v) for k, v in obj.items()}
    if t in (list, tuple, set, frozenset):
        return t(map(inside, obj))
    if _is_enum(obj):
        return inside(_enum_class_to_dict(obj, enum_values))
    if convert is not None:
        with contextlib.suppress(Exception):
            return inside(convert(obj))
    return obj


def _convert_top_level_to_dict(
    obj: Any,
    *,
    fuzzy_parse: bool,
    str_type: Literal["json", "xml"] | None,
    parser: Callable[[str], Any] | None,
    prioritize_model_dump: bool,
    use_enum_values: bool,
    **kwargs: Any,
) -> dict[str, Any]:
    if isinstance(obj, set):
        return {v: v for v in obj}

    if _is_enum(obj):
        return _enum_class_to_dict(obj, use_enum_values)

    if isinstance(obj, Mapping):
        return dict(obj)

    if obj is None or type(obj).__name__ in _UNDEFINED:
        return {}

    if isinstance(obj, str):
        return _parse_str(
            obj,
            fuzzy_parse=fuzzy_parse,
            str_type=str_type,
            parser=parser,
            **kwargs,
        )

    try:
        if not isinstance(obj, Sequence):
            converted = _object_to_mapping_like(
                obj, prioritize_model_dump=prioritize_model_dump, **kwargs
            )
            if isinstance(converted, str):
                return _parse_str(
                    converted,
                    fuzzy_parse=fuzzy_parse,
                    str_type="json",
                    parser=None,
                )
            if isinstance(converted, Mapping):
                return dict(converted)
            if isinstance(converted, Iterable) and not isinstance(
                converted, str | bytes | bytearray
            ):
                return dict(enumerate(converted))
            return dict(converted)

    except Exception:  # noqa: S110  # intentional: exhausts every conversion strategy before giving up
        pass

    if isinstance(obj, Iterable) and not isinstance(obj, str | bytes | bytearray):
        return dict(enumerate(obj))

    with contextlib.suppress(Exception):
        if dataclasses.is_dataclass(obj):
            return dataclasses.asdict(obj)

    return dict(obj)


def to_dict(
    input_: Any,
    /,
    *,
    prioritize_model_dump: bool = True,
    fuzzy_parse: bool = False,
    suppress: bool = False,
    str_type: Literal["json", "xml"] | None = "json",
    parser: Callable[[str], Any] | None = None,
    recursive: bool = False,
    max_recursive_depth: int | None = None,
    recursive_python_only: bool = True,
    use_enum_values: bool = False,
    use_model_dump: bool | None = None,  # deprecated
    **kwargs: Any,
) -> dict[str, Any]:
    """Convert various input types to a dictionary.

    A string input is parsed (JSON by default, XML with ``str_type="xml"``, or ``parser``).

    With ``recursive=True`` the mappings, sequences and sets inside the input are walked up to
    ``max_recursive_depth`` levels, enum classes become member mappings, and, unless
    ``recursive_python_only`` is true, other objects are converted through ``model_dump``,
    ``to_dict`` and the like. Strings inside the structure are left as they are, even when they
    hold JSON: ``to_dict({"a": '{"b": 1}'}, recursive=True)`` returns ``{"a": '{"b": 1}'}``.
    """
    if use_model_dump is not None:
        prioritize_model_dump = use_model_dump

    try:
        if not isinstance(max_recursive_depth, int):
            max_depth = 5
        else:
            if max_recursive_depth < 0:
                raise ValueError("max_recursive_depth must be a non-negative integer")
            if max_recursive_depth > 10:
                raise ValueError("max_recursive_depth must be less than or equal to 10")
            max_depth = max_recursive_depth

        obj = input_
        if recursive:
            convert = None
            if not recursive_python_only:
                convert = partial(
                    _object_to_mapping_like, prioritize_model_dump=prioritize_model_dump
                )
            obj = _walked(obj, max_depth, convert, use_enum_values)

        return _convert_top_level_to_dict(
            obj,
            fuzzy_parse=fuzzy_parse,
            str_type=str_type,
            parser=parser,
            prioritize_model_dump=prioritize_model_dump,
            use_enum_values=use_enum_values,
            **kwargs,
        )

    except Exception:
        if suppress or input_ == "":
            return {}
        raise
