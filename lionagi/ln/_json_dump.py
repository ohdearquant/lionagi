# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Writing JSON with the standard library's ``json``, and what a value it has no form for becomes."""

from __future__ import annotations

import dataclasses
import datetime as dt
import decimal
import inspect
import json
import math
import re
from collections.abc import Callable, Iterable, Mapping
from enum import Enum
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal, NoReturn, overload
from uuid import UUID

from ._json_load import json_loads

__all__ = (
    "get_json_default",
    "json_dumpb",
    "json_dumps",
)

# Types written without asking default(). With passthrough_datetime set, only UUID is.
_NATIVE = (dt.datetime, dt.date, dt.time, UUID)
_SERIALIZATION_METHODS = ("model_dump", "to_dict", "dict")
# A value inside a `Params` or a `DataClass` is asked in this order: what an Element writes of itself names its class,
# which `model_dump` leaves out.
_PROJECTION_METHODS = ("to_dict", "model_dump", "dict")

# helpers

_ADDR_PAT = re.compile(r" at 0x[0-9A-Fa-f]+")


def _clip(s: str, limit: int) -> str:
    return s if len(s) <= limit else f"{s[:limit]}...(+{len(s) - limit} chars)"


def _normalize_for_sorting(x: Any) -> str:
    """Normalize repr/str to remove process-specific addresses."""
    s = str(x)
    return _ADDR_PAT.sub(" at 0x?", s)


def _stable_sorted_iterable(o: Iterable[Any]) -> list[Any]:
    """Deterministic ordering for sets (incl. mixed types); key=(class name,
    normalized str) avoids cross-type comparisons and address variance."""
    return sorted(o, key=lambda x: (x.__class__.__name__, _normalize_for_sorting(x)))


def _safe_exception_payload(ex: Exception) -> dict[str, str]:
    return {"type": ex.__class__.__name__, "message": str(ex)}


# default() factory


def get_json_default(
    *,
    order: list[type] | None = None,
    additional: Mapping[type, Callable[[Any], Any]] | None = None,
    extend_default: bool = True,
    deterministic_sets: bool = False,
    decimal_as_float: bool = False,
    enum_as_name: bool = False,
    passthrough_datetime: bool = False,
    safe_fallback: bool = False,
    fallback_clip: int = 2048,
) -> Callable[[Any], Any]:
    """Build the ``default=`` of ``json_dumps``: what a path, a Decimal, a set or a model is written as."""
    in_order = _stable_sorted_iterable if deterministic_sets else list
    ser: dict[type, Callable[[Any], Any]] = {}
    if passthrough_datetime:
        ser[dt.datetime] = lambda o: o.isoformat()
    if enum_as_name:
        ser[Enum] = lambda e: e.name
    ser |= {
        Path: str,
        decimal.Decimal: float if decimal_as_float else str,
        set: in_order,
        frozenset: in_order,
    }
    types = [*ser, *(order or ())] if extend_default or not order else list(order)
    if not passthrough_datetime:
        types = [t for t in types if t not in _NATIVE]  # default() is never asked about these
    ser.update(additional or {})
    cache: dict[type, Callable[[Any], Any]] = {}

    def default(obj: Any) -> Any:
        typ = obj.__class__
        func = cache.get(typ)
        if func is None:
            func = next((ser[t] for t in types if t in ser and issubclass(typ, t)), None)
            if func is None:
                # Duck-typed support for common data holders
                for m in _SERIALIZATION_METHODS:
                    md = getattr(obj, m, None)
                    if callable(md):
                        try:
                            return md()
                        except RecursionError:
                            raise
                        except Exception:  # noqa: S112  # the next one may do
                            continue
                if safe_fallback:
                    if isinstance(obj, Exception):
                        return _safe_exception_payload(obj)
                    return _clip(repr(obj), fallback_clip)
                raise TypeError(f"Type is not JSON serializable: {typ.__name__}")
            cache[typ] = func
        return func(obj)

    return default


@lru_cache(maxsize=128)
def _cached_default(
    deterministic_sets: bool,
    decimal_as_float: bool,
    enum_as_name: bool,
    passthrough_datetime: bool,
    safe_fallback: bool,
    fallback_clip: int,
):
    return get_json_default(
        deterministic_sets=deterministic_sets,
        decimal_as_float=decimal_as_float,
        enum_as_name=enum_as_name,
        passthrough_datetime=passthrough_datetime,
        safe_fallback=safe_fallback,
        fallback_clip=fallback_clip,
    )


# writing


class _NonFiniteError(Exception):
    """A float JSON cannot write. Each container it passes through puts its own step before the path."""

    def __init__(self) -> None:
        super().__init__()
        self.path = ""


class _Plain:
    """Turns a value into text, numbers, lists and dicts that ``json`` writes without asking back.

    What it does before ``default`` is asked: ``datetime``, ``date``, ``time`` and ``UUID`` as text, an ``Enum`` member by
    its value or its name, a dataclass by its fields without those that start with ``_``. A key becomes its text.
    """

    __slots__ = (
        "check_non_finite",
        "default",
        "enum_as_name",
        "naive_utc",
        "passthrough_datetime",
        "utc_z",
    )

    def __init__(
        self,
        default: Callable[[Any], Any],
        *,
        naive_utc: bool = False,
        utc_z: bool = False,
        passthrough_datetime: bool = False,
        check_non_finite: bool = False,
        enum_as_name: bool = False,
    ) -> None:
        self.default = default
        self.naive_utc = naive_utc
        self.utc_z = utc_z
        self.passthrough_datetime = passthrough_datetime
        self.check_non_finite = check_non_finite
        self.enum_as_name = enum_as_name

    def value(self, obj: Any) -> Any:
        cls = type(obj)
        if cls is str or cls is int or cls is bool or obj is None:
            return obj
        if cls is float:
            return self._float(obj)
        if cls is dict:
            return self._dict(obj)
        if cls is list or cls is tuple:
            return self._list(obj)
        if isinstance(obj, Enum):
            return self.value(obj.name if self.enum_as_name else obj.value)
        if isinstance(obj, str):
            return str.__str__(obj)
        if isinstance(obj, int):
            return int.__int__(obj)
        if isinstance(obj, float):
            return self._float(float.__float__(obj))
        if isinstance(obj, _NATIVE) and (isinstance(obj, UUID) or not self.passthrough_datetime):
            return self._text(obj)
        if isinstance(obj, list | tuple):
            return self._list(obj)
        if isinstance(obj, Mapping):
            return self._dict(obj)
        return self._other(obj)

    def _other(self, obj: Any) -> Any:
        cls = type(obj)
        if hasattr(cls, "__dataclass_fields__"):
            names = (f.name for f in dataclasses.fields(obj))
            return self._dict({n: getattr(obj, n) for n in names if not n.startswith("_")})
        try:
            converted = self.default(obj)
        except RecursionError:
            raise
        except Exception as exc:
            raise TypeError(f"Type is not JSON serializable: {cls.__name__}") from exc
        return self.value(converted)

    def _float(self, obj: float) -> float | None:
        if math.isfinite(obj):
            return obj
        if self.check_non_finite:
            raise _NonFiniteError
        return None

    def _text(self, obj: dt.datetime | dt.date | dt.time | UUID) -> str:
        if not isinstance(obj, dt.datetime):
            return str(obj)
        text = obj.isoformat()
        if obj.tzinfo is None:
            if not self.naive_utc:
                return text
            text += "+00:00"
        return text[:-6] + "Z" if self.utc_z and text.endswith("+00:00") else text

    def _list(self, obj: list | tuple) -> list:
        out = []
        for item in obj:
            try:
                out.append(self.value(item))
            except _NonFiniteError as exc:
                exc.path = f"[{len(out)}]{exc.path}"
                raise
        return out

    def _dict(self, obj: Mapping) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for key, item in obj.items():
            try:
                out[key if type(key) is str else self._key(key)] = self.value(item)
            except _NonFiniteError as exc:
                exc.path = f".{key}{exc.path}"
                raise
        return out

    def _key(self, key: Any) -> str:
        if isinstance(key, Enum):
            return self._key(key.name if self.enum_as_name else key.value)
        if isinstance(key, str):
            return str.__str__(key)
        if key is None or isinstance(key, int | float):
            return json.dumps(self.value(key))
        if isinstance(key, _NATIVE):
            return self._text(key)
        raise TypeError(f"Dict key has no JSON text: {type(key).__name__}")


def _raise_non_finite(path: str) -> NoReturn:
    raise ValueError(
        f"cannot serialize non-finite float at {path}: JSON has no "
        "representation for inf, -inf or nan, and writing it records "
        "something no reader can recover -- a null indistinguishable from a "
        "real one, or the tokens NaN and Infinity that strict parsers reject"
    )


@lru_cache(maxsize=4)
def _encoder(pretty: bool, sort_keys: bool) -> json.JSONEncoder:
    return json.JSONEncoder(
        ensure_ascii=False,
        check_circular=False,
        allow_nan=False,
        sort_keys=sort_keys,
        indent=2 if pretty else None,
        separators=(",", ": ") if pretty else (",", ":"),
    )


def _dumpb(obj: Any, plain: _Plain, *, pretty: bool = False, sort_keys: bool = False) -> bytes:
    try:
        text = _encoder(pretty, sort_keys).encode(plain.value(obj))
    except _NonFiniteError as exc:
        _raise_non_finite(f"${exc.path}")
    except RecursionError:  # nested past what Python can follow, or it holds itself
        raise TypeError("Recursion limit reached") from None
    try:
        return text.encode("utf-8")
    except UnicodeEncodeError:
        raise TypeError("str is not valid UTF-8: surrogates not allowed") from None


# `to_dict(mode="json")` of a `Params` or a `DataClass`


def _takes_mode(function: Callable[..., Any]) -> bool:
    try:
        parameters = inspect.signature(function).parameters
    except (TypeError, ValueError):
        return False
    return any(
        p.kind is p.VAR_KEYWORD
        or (p.name == "mode" and p.kind in (p.POSITIONAL_OR_KEYWORD, p.KEYWORD_ONLY))
        for p in parameters.values()
    )


# any other callable may have no hash, so only a function is remembered
_function_takes_mode = lru_cache(maxsize=256)(_takes_mode)


class _Projected(_Plain):
    """`_Plain` for a value whose parts write themselves where they can. What they raise is raised as it is."""

    __slots__ = ()

    def _other(self, obj: Any) -> Any:
        return self.value(self._own(obj))

    def _own(self, obj: Any) -> Any:
        from .types.base import _Declared

        if dataclasses.is_dataclass(obj) and not isinstance(obj, _Declared | type):
            return {f.name: getattr(obj, f.name) for f in dataclasses.fields(obj)}
        for name in _PROJECTION_METHODS:
            method = getattr(obj, name, None)
            if not callable(method):
                continue
            function = getattr(method, "__func__", method)
            # the to_dict of `_Declared` itself would only do for a part what is done here for the whole
            if name == "dict" or function is _Declared.to_dict:
                return method()
            takes_mode = _function_takes_mode if inspect.isfunction(function) else _takes_mode
            return method(mode="json") if takes_mode(function) else method()
        return self.default(obj)


def _to_json_value(obj: Any) -> Any:
    """Return a JSON-compatible value: written as JSON and read back by ``json_loads``."""
    default = _cached_default(False, False, False, False, False, 2048)
    return json_loads(_dumpb(obj, _Projected(default, check_non_finite=True)))


# dump helpers


def json_dumpb(
    obj: Any,
    *,
    pretty: bool = False,
    sort_keys: bool = False,
    naive_utc: bool = False,
    utc_z: bool = False,
    append_newline: bool = False,
    deterministic_sets: bool = False,
    decimal_as_float: bool = False,
    enum_as_name: bool = False,
    passthrough_datetime: bool = False,
    safe_fallback: bool = False,
    fallback_clip: int = 2048,
    check_non_finite: bool = False,
    default: Callable[[Any], Any] | None = None,
) -> bytes:
    """Serialize to UTF-8 bytes; safe_fallback=True for logging only.

    A dict key that is no text is written as its text: a number, `None`, a date, a UUID, a member of an `Enum`.
    Where two keys have one text, the last one is written. Any other key raises TypeError.

    Pass check_non_finite=True to raise ValueError instead of silently
    writing inf/-inf/nan as `null` — prefer it wherever the result is
    persisted or handed to another system. See
    docs/internals/agent-runtime.md#non-finite-float-detection for what it covers.
    """
    if default is None:
        default = _cached_default(
            deterministic_sets=deterministic_sets,
            decimal_as_float=decimal_as_float,
            enum_as_name=enum_as_name,
            passthrough_datetime=passthrough_datetime,
            safe_fallback=safe_fallback,
            fallback_clip=fallback_clip,
        )
    plain = _Plain(
        default,
        naive_utc=naive_utc,
        utc_z=utc_z,
        passthrough_datetime=passthrough_datetime,
        check_non_finite=check_non_finite,
        enum_as_name=enum_as_name,
    )
    out = _dumpb(obj, plain, pretty=pretty, sort_keys=sort_keys)
    return out + b"\n" if append_newline else out


@overload
def json_dumps(
    obj: Any,
    /,
    *,
    decode: Literal[True] = True,
    as_loaded: Literal[False] = False,
    **kwargs: Any,
) -> str: ...


@overload
def json_dumps(
    obj: Any,
    /,
    *,
    decode: Literal[False],
    as_loaded: Literal[False] = False,
    **kwargs: Any,
) -> bytes: ...


@overload
def json_dumps(
    obj: Any,
    /,
    *,
    decode: Literal[True] = True,
    as_loaded: Literal[True],
    **kwargs: Any,
) -> Any: ...


def json_dumps(
    obj: Any,
    /,
    *,
    decode: bool = True,
    as_loaded: bool = False,
    **kwargs: Any,
) -> str | bytes | Any:
    """Serialize to str (default), bytes, or re-parsed dict/list; raises ValueError if as_loaded without decode."""
    if as_loaded and not decode:
        raise ValueError("as_loaded=True requires decode=True")
    out = json_dumpb(obj, **kwargs)
    if not decode:
        return out
    return json_loads(out) if as_loaded else out.decode("utf-8")
