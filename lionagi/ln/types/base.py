# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from collections.abc import Collection, MutableMapping
from dataclasses import MISSING, dataclass, fields
from enum import Enum as _Enum
from typing import Any, ClassVar, Literal, Self
from weakref import finalize

from typing_extensions import TypedDict

from ._sentinel import Undefined, Unset, _says_nothing

__all__ = (
    "Enum",
    "ModelConfig",
    "Params",
    "DataClass",
    "Meta",
    "KeysDict",
    "KeysLike",
)


class Enum(_Enum):
    """Enhanced Enum with allowed() classmethod."""

    @classmethod
    def allowed(cls) -> tuple[str, ...]:
        return tuple(e.value for e in cls)


class KeysDict(TypedDict, total=False):
    """TypedDict for keys dictionary."""

    key: Any


@dataclass(slots=True, frozen=True)
class ModelConfig:
    """Serialization and validation flags for Params/DataClass subclasses."""

    # What to_dict leaves out beside Undefined and Unset
    none_as_sentinel: bool = False
    empty_as_sentinel: bool = False

    # Validation
    strict: bool = False
    prefill_unset: bool = True

    # Serialization
    use_enum_values: bool = False
    serialize_exclude: frozenset[str] = frozenset()


@dataclass(slots=True, frozen=True)
class _FieldLayout:
    declared: tuple[Any, ...]
    names: tuple[str, ...]
    allowed: frozenset[str]


# Keyed off the type rather than stored on it: any attribute name this could use is
# also a name a subclass may declare as a field, and under slots that field becomes a
# descriptor in the class namespace which reads back as a cached layout. Keyed on
# id() rather than the type itself because a metaclass may overload __eq__/__hash__,
# which would collide two unrelated models onto one layout. An int key holds no
# reference, so the type stays collectable; the finalizer is what stops a dead type's
# entry from being served to whatever later type reuses its id. Uncapped, so nothing
# evicts.
_LAYOUTS: MutableMapping[int, _FieldLayout] = {}


def _field_layout(model_type: type[Any]) -> _FieldLayout:
    """One immutable public-field layout per model type, keyed on that type's identity."""
    key = id(model_type)
    cached = _LAYOUTS.get(key)
    if cached is not None:
        return cached
    declared = tuple(
        field_info for field_info in fields(model_type) if not field_info.name.startswith("_")
    )
    names = tuple(field_info.name for field_info in declared)
    layout = _FieldLayout(declared=declared, names=names, allowed=frozenset(names))
    _LAYOUTS[key] = layout
    finalize(model_type, _LAYOUTS.pop, key, None)
    return layout


class _Declared:
    """What `Params` and `DataClass` both do with the fields a subclass declares. A name that begins with `_` is none."""

    __slots__ = ()
    _config: ClassVar[ModelConfig] = ModelConfig()

    @classmethod
    def field_names(cls) -> tuple[str, ...]:
        """Return public fields in inherited dataclass declaration order."""
        return _field_layout(cls).names

    @classmethod
    def allowed(cls) -> frozenset[str]:
        """Return the immutable membership view of declared public fields."""
        return _field_layout(cls).allowed

    def _validate(self) -> None:
        config = self._config
        for name in _field_layout(type(self)).names:
            value = getattr(self, name, Undefined)
            if config.strict and self._is_sentinel(value):
                raise ValueError(f"Missing required parameter: {name}")
            if config.prefill_unset and value is Undefined:
                self._set(name, Unset)

    def _set(self, name: str, value: Any) -> None:
        setattr(self, name, value)

    @classmethod
    def _is_sentinel(cls, value: Any) -> bool:
        return _says_nothing(
            value, none=cls._config.none_as_sentinel, empty=cls._config.empty_as_sentinel
        )

    @classmethod
    def _normalize_value(cls, value: Any) -> Any:
        """Apply use_enum_values coercion before serialization."""
        if cls._config.use_enum_values and isinstance(value, _Enum):
            return value.value
        return value

    def to_dict(
        self,
        exclude: Collection[str] | None = None,
        *,
        mode: Literal["python", "json"] = "python",
    ) -> dict[str, Any]:
        excluded = frozenset(exclude or ())
        data: dict[str, Any] = {}
        for name in _field_layout(type(self)).names:
            if name in excluded:
                continue
            value = getattr(self, name, Undefined)
            if not self._is_sentinel(value):
                data[name] = self._normalize_value(value)
        if mode == "python":
            return data
        if mode == "json":
            from .._json_dump import _to_json_value

            return _to_json_value(data)
        raise ValueError(f"Unsupported serialization mode: {mode!r}")

    def _field_state(self) -> dict[str, Any]:
        """Every field as it is held, with what `to_dict` leaves out."""
        return {name: getattr(self, name, Undefined) for name in _field_layout(type(self)).names}

    def __eq__(self, other: object) -> bool:
        """Whether the other is of the same class and its fields are equal."""
        if type(self) is not type(other):
            return False
        for name in _field_layout(type(self)).names:
            mine, its = getattr(self, name, Undefined), getattr(other, name, Undefined)
            if mine is not its and not mine == its:
                return False
        return True


@dataclass(slots=True, frozen=True, init=False, eq=False)
class Params(_Declared):
    """Immutable keyword-argument parameter bag; configure via _config = ModelConfig(...)."""

    def __init__(self, **kwargs: Any):
        layout = _field_layout(type(self))
        unknown = next((key for key in kwargs if key not in layout.allowed), None)
        if unknown is not None:
            raise ValueError(f"Invalid parameter: {unknown}")

        for field_info in layout.declared:
            if field_info.name in kwargs:
                value = kwargs[field_info.name]
            elif field_info.default is not MISSING:
                value = field_info.default
            elif field_info.default_factory is not MISSING:
                value = field_info.default_factory()
            else:
                value = Undefined
            self._set(field_info.name, value)

        self._validate()

    def _set(self, name: str, value: Any) -> None:
        object.__setattr__(self, name, value)

    def default_kw(self) -> Any:
        dict_ = self.to_dict()

        # Merge both 'kwargs' and 'kw' conventions into a single flat dict.
        kw_ = {}
        kw_.update(dict_.pop("kwargs", {}))
        kw_.update(dict_.pop("kw", {}))
        dict_.update(kw_)
        return dict_

    def __hash__(self) -> int:
        return hash((type(self), *self._field_state().values()))

    def with_updates(self, **kwargs: Any) -> Self:
        """Return a new instance with updated fields."""
        return type(self)(**self._field_state() | kwargs)


@dataclass(slots=True, eq=False)
class DataClass(_Declared):
    """Unhashable mutable dataclass with sentinel-aware serialization.

    Configure serialization through ``_config = ModelConfig(...)``.
    """

    __hash__ = None

    def __post_init__(self):
        self._validate()

    def with_updates(self, **kwargs: Any) -> Self:
        """Return a new instance with updated fields."""
        layout = _field_layout(type(self))
        unknown = next((name for name in kwargs if name not in layout.allowed), None)
        if unknown is not None:
            raise TypeError(
                f"{type(self).__name__}.__init__() got an unexpected keyword argument {unknown!r}"
            )

        held = self._field_state() | kwargs
        given = {field.name: held.pop(field.name) for field in layout.declared if field.init}
        updated = type(self)(**given)
        for name, value in held.items():  # the fields a constructor does not take
            setattr(updated, name, value)
        if held:
            updated._validate()
        return updated


# Concrete key-container types accepted by fuzzy_match_keys. Bare ``str`` is
# intentionally excluded: iterating a str yields characters, not key names.
KeysLike = list[str] | tuple[str, ...] | set[str] | frozenset[str] | KeysDict


@dataclass(frozen=True, slots=True)
class Meta:
    """Immutable metadata container for field templates and other configurations."""

    key: str
    value: Any
