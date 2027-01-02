# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""What everything with an id of its own is made from, and the record of one piece of work."""

from __future__ import annotations

import contextlib
import datetime as dt
from collections.abc import Iterable, Mapping, Sequence
from enum import Enum as _Enum
from typing import Any, ClassVar, Generic, Literal, Protocol, TypeAlias, TypeVar, runtime_checkable
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, field_serializer, field_validator

from lionagi import ln
from lionagi._class_registry import _cut, _quoted, get_class
from lionagi.ln import to_dict
from lionagi.ln._json_dump import get_json_default, json_dumps
from lionagi.ln._json_load import json_loads
from lionagi.ln._utils import now_utc
from lionagi.ln.fuzzy._to_dict import _METHODS
from lionagi.ln.types import Unset, UnsetType, not_sentinel

__all__ = (
    "DEFAULT_ELEMENT_SERIALIZER",
    "ID",
    "Element",
    "EventStatus",
    "Execution",
    "Observable",
    "validate_order",
)


@runtime_checkable
class Observable(Protocol):
    """A thing with durable identity, held by its id in a Session or a store.

    Admission is structural, not nominal: any object exposing ``id`` satisfies
    ``isinstance(obj, Observable)``, whether or not it inherits this class.
    This is intentional (see CLAUDE.md, "Key Design Patterns") and guarded by
    ``tests/conversation/test_observable_protocol.py`` -- do not narrow it to
    inheritance-only admission.
    """

    @property
    def id(self) -> object:
        """Unique, durable identifier."""
        ...


class Element(BaseModel):
    """Pydantic base with UUID id, creation timestamp, and metadata dict.

    Structurally satisfies the ``Observable`` protocol through its ``id`` field;
    it does not inherit ``Observable`` (a runtime-checkable Protocol cannot be a
    pydantic base), and does not need to: a lookup by id asks for an ``id``, not for the class.
    """

    model_config = ConfigDict(
        arbitrary_types_allowed=True,
        use_enum_values=True,
        populate_by_name=True,
        extra="forbid",
    )

    # The fields a class had in lionagi 1.x and has not now, for `_without_1x_fields`.
    _FIELDS_IN_1X: ClassVar[tuple[str, ...]] = ()

    id: UUID = Field(
        default_factory=uuid4,
        title="ID",
        description="Unique identifier for this element.",
        frozen=True,
    )
    created_at: float = Field(
        default_factory=lambda: now_utc().timestamp(),
        title="Creation Timestamp",
        description="Timestamp of element creation.",
        frozen=True,
    )
    metadata: dict = Field(
        default_factory=dict,
        title="Metadata",
        description="Additional data for this element.",
    )

    @field_validator("metadata", mode="before")
    def _validate_meta_integrity(cls, val: Any) -> dict:
        """A mapping, or what has the form of one: an object with fields, or the JSON text of an object.
        Reject lion_class mismatch."""
        if val is None:
            return {}
        if not isinstance(val, dict):
            val = _as_mapping(val)
        if "lion_class" in val:
            if val["lion_class"] != cls.class_name(full=True):
                raise ValueError("Metadata class mismatch.")
        return val

    @field_validator("created_at", mode="before")
    def _coerce_created_at(cls, val: float | dt.datetime | str | None) -> float:
        """Coerce created_at to a UTC float timestamp."""
        if val is None:
            return now_utc().timestamp()
        if isinstance(val, float):
            return val
        if isinstance(val, dt.datetime):
            return val.timestamp()
        if isinstance(val, str):
            try:
                # e.g. "2025-08-30 10:54:59.310329" -> ISO by swapping space for T
                iso_string = val.replace(" ", "T")
                parsed_dt = dt.datetime.fromisoformat(iso_string)

                # Naive datetime (no timezone) is treated as UTC.
                if parsed_dt.tzinfo is None:
                    parsed_dt = parsed_dt.replace(tzinfo=dt.UTC)

                return parsed_dt.timestamp()
            except ValueError:
                try:
                    return float(val)
                except ValueError:
                    raise ValueError(f"Invalid datetime string: {val}") from None
        try:
            return float(val)  # type: ignore
        except Exception:
            raise ValueError(f"Invalid created_at: {val}") from None

    @field_validator("id", mode="before")
    def _ensure_uuid(cls, val: UUID | str) -> UUID:
        """Coerce id to UUID."""
        if isinstance(val, UUID):
            return val
        return UUID(str(val))

    @field_serializer("id")
    def _serialize_id_type(self, val: UUID) -> str:
        """Serialize id to string."""
        return str(val)

    @property
    def created_datetime(self) -> dt.datetime:
        """Creation time as a UTC-aware datetime."""
        return dt.datetime.fromtimestamp(self.created_at, tz=dt.UTC)

    def __eq__(self, other: Any) -> bool:
        """Compare by id."""
        if not isinstance(other, Element):
            return NotImplemented
        return self.id == other.id

    def __hash__(self) -> int:
        """Hash by id."""
        return hash(self.id)

    def __bool__(self) -> bool:
        """Always True."""
        return True

    @classmethod
    def class_name(cls, full: bool = False) -> str:
        """Return class name; full=True returns fully qualified name."""
        if full:
            return f"{cls.__module__}.{cls.__qualname__}"
        return cls.__name__

    def _to_dict(self, **kw) -> dict:
        """kw for model_dump."""
        dict_ = self.model_dump(**kw)
        if "metadata" in dict_:  # `include` and `exclude` may leave it out
            dict_["metadata"].update({"lion_class": self.class_name(full=True)})
        return {k: v for k, v in dict_.items() if not_sentinel(v)}

    def to_dict(
        self,
        mode: Literal["python", "json", "db"] = "python",
        db_meta_key: str | None = None,
        **kw,
    ) -> dict:
        """Serialize to dict; mode='db' renames metadata to db_meta_key."""
        if mode == "python":
            return self._to_dict(**kw)
        if mode == "json":
            return json_loads(self.to_json(decode=False, **kw))
        if mode == "db":
            dict_ = json_loads(self.to_json(decode=False, **kw))
            dict_[db_meta_key or "node_metadata"] = dict_.pop("metadata", {})
            return dict_
        raise ValueError(f"Unsupported mode: {mode}")

    @classmethod
    def from_dict(cls, data: dict) -> Element:
        """Deserialize dict into Element or the subclass named by lion_class in metadata."""
        # Shallow copy so we don't mutate the caller's dict; metadata is popped from below.
        data = dict(data)

        saved, of_a_row = data.pop("metadata", None), data.pop("node_metadata", None)
        metadata = _mapping(saved if of_a_row is None else of_a_row)
        if "lion_class" in metadata:
            subcls: str = metadata.pop("lion_class")
            if subcls not in (Element.class_name(full=True), cls.class_name(full=True)):
                # get_class resolves both fully-qualified names and legacy
                # short names (data persisted before full-name adoption), and
                # imports a module only under an allowed prefix, with its parents.
                subcls_type = _lion_class_type(subcls, cls)
                # Another class restores through its own from_dict, a staticmethod included, or
                # through this one again with itself as cls, so that model_validate applies its
                # schema. The class already restoring stops here: a from_dict of its own that calls
                # super() into this one would otherwise run a second time for the same data.
                if subcls_type is not cls:
                    data["metadata"] = metadata
                    return subcls_type.from_dict(data)
        data["metadata"] = metadata
        return cls.model_validate(cls._without_1x_fields(data))

    @classmethod
    def _without_1x_fields(cls, data: dict[str, Any]) -> dict[str, Any]:
        """Saved `data`, a dict of the caller's own, without the fields that only lionagi 1.x had. What one held is
        in the metadata under its name, or under `<name>_1x` where the metadata has that name already."""
        for name in cls._FIELDS_IN_1X:
            if name not in data or name in cls.model_fields:
                continue
            value = data.pop(name)
            if value is None or (isinstance(value, str | list | dict) and not value):
                continue
            data["metadata"] = metadata = _mapping(data.get("metadata"))
            while name in metadata:
                name += "_1x"
            metadata[name] = value
        return data

    def to_json(self, decode: bool = True, **kw) -> str:
        """Serialize to JSON string.

        Raises ValueError if the element holds inf, -inf or nan: JSON cannot
        represent them and they would be written as `null`, which no reader can
        tell apart from a genuine null once the element has been stored.
        """
        kw.pop("mode", None)
        dict_ = self._to_dict(**kw)
        return json_dumps(
            dict_,
            default=DEFAULT_ELEMENT_SERIALIZER,
            decode=decode,
            check_non_finite=True,
        )

    @classmethod
    def from_json(cls, json_str: str) -> Element:
        """Deserialize JSON string into Element or subclass."""
        return cls.from_dict(json_loads(json_str))


def _lion_class_type(lion_class: Any, asked: type[Element]) -> type[Element]:
    """Resolve a ``lion_class`` from serialized metadata to ``asked`` or a class under it.

    Raises ValueError for a name that is not a string, that resolves to nothing
    lionagi may load, or that names any other type (ADR-0166 D2).
    """
    if not isinstance(lion_class, str):
        shown = _cut(type(lion_class).__name__)
        raise ValueError(f"metadata lion_class must be a string, got {shown}")
    try:
        resolved = get_class(lion_class)
    except ValueError as exc:
        # get_class's message names the class, cut short, and carries the remedy
        # and, when loading failed, the reason; the name is not repeated here.
        raise ValueError(f"metadata lion_class cannot be loaded: {exc}") from exc
    if not issubclass(resolved, Element):
        raise ValueError(f"metadata lion_class {_quoted(lion_class)} is not an Element subclass")
    if not issubclass(resolved, asked):
        raise ValueError(
            f"metadata lion_class {_quoted(lion_class)} is not {asked.class_name()} or a subclass of it; "
            "load it with Element.from_dict, or with its own class"
        )
    return resolved


def _as_mapping(given: Any) -> dict[str, Any]:
    """`given` as a dict, by `to_dict` where that reads fields of it."""
    read, why = None, None
    if _has_fields(given):
        try:
            read = to_dict(given, recursive=True)
        except Exception as e:  # noqa: BLE001 - a method of the object may raise anything
            why = e
    if not isinstance(read, dict):
        raise ValueError(f"metadata must be a mapping, got {_cut(type(given).__name__)}") from why
    return read


def _has_fields(given: Any) -> bool:
    """Whether `to_dict` reads fields of it. It numbers the values of a list, and makes an empty dict of an empty text."""
    if isinstance(given, str):
        return bool(given)
    if isinstance(given, Mapping) or not isinstance(given, Iterable):
        return True
    if isinstance(given, Sequence | set):
        return False
    return any(hasattr(given, name) for name in _METHODS) or bool(getattr(given, "__dict__", None))


def _mapping(metadata: Any) -> dict[str, Any]:
    """A copy of saved metadata, `{}` where there is none."""
    if metadata is None:
        return {}
    if not isinstance(metadata, Mapping):
        raise ValueError(f"saved metadata must be a mapping, got {_cut(type(metadata).__name__)}")
    return dict(metadata)


DEFAULT_ELEMENT_SERIALIZER = get_json_default(
    order=[Element, BaseModel],
    additional={
        Element: lambda o: o.to_dict(),
        BaseModel: lambda o: o.model_dump(mode="json"),
    },
)


# The types an ordering is usually made of. None has an ``id``.
_NOT_OBSERVABLE = frozenset((UUID, str, list, tuple, set, dict, type(None)))


def _is_observable(obj: Any) -> bool:
    """``isinstance(obj, Observable)``, at less cost for an Element and for a value that is no item.

    A check against a runtime protocol reads the protocol's members again at every call, which takes
    CPython 3.11 microseconds, and a lookup by id asks this of each value it is given.
    """
    return isinstance(obj, Element) or (
        type(obj) not in _NOT_OBSERVABLE and isinstance(obj, Observable)
    )


def _observable_uuid(obj: Observable) -> UUID:
    """Extract an Observable's ``id`` as a UUID (coercing a string id).

    Shared by ``validate_order`` and ``ID.get_id`` so every id-resolution path
    accepts the same structural contract -- any object exposing an
    ``id``, not only nominal Element subclasses.
    """
    oid = obj.id
    return oid if isinstance(oid, UUID) else UUID(str(oid))


def validate_order(order: Any) -> list[UUID]:
    """Flatten an ordering (Observable, UUID, str, nested list, or dict) into a list of UUIDs."""
    if _is_observable(order):
        return [_observable_uuid(order)]
    if isinstance(order, Mapping):
        order = list(order.keys())

    stack = [order]
    out: list[UUID] = []
    while stack:
        cur = stack.pop()
        if cur is None:
            continue
        if _is_observable(cur):
            out.append(_observable_uuid(cur))
        elif isinstance(cur, UUID):
            out.append(cur)
        elif isinstance(cur, str):
            out.append(UUID(cur))
        elif isinstance(cur, list | tuple | set):
            stack.extend(reversed([*cur]))  # a set has no order to go back through
        else:
            raise ValueError("Invalid item in order.")

    return [] if not out else out


E = TypeVar("E", bound=Element)


class ID(Generic[E]):
    """Type aliases and helpers for extracting UUIDs from Elements, strings, or UUIDs."""

    ID: TypeAlias = UUID
    Item: TypeAlias = E | Element  # type: ignore
    Ref: TypeAlias = UUID | E | str  # type: ignore
    IDSeq: TypeAlias = Sequence[UUID]
    ItemSeq: TypeAlias = Sequence[E]
    RefSeq: TypeAlias = ItemSeq | Sequence[Ref]  # type: ignore

    @staticmethod
    def get_id(item: E) -> UUID:
        """Return UUID from an Observable, UUID, or str; raises ValueError otherwise.

        Resolution is structural: any object exposing an ``id`` (an Element or a
        duck-typed item) resolves, not just nominal Element subclasses, so what a
        Session or a store holds can be looked up or removed by identity.
        """
        if isinstance(item, UUID):
            return item
        if _is_observable(item):
            return _observable_uuid(item)
        if isinstance(item, str):
            return UUID(item)
        raise ValueError("Cannot get ID from item.")

    @staticmethod
    def is_id(item: Any) -> bool:
        """Return True if item can be converted to a UUID."""
        try:
            ID.get_id(item)  # type: ignore
            return True
        except ValueError:
            return False


_SIMPLE_TYPE = (str, bytes, bytearray, int, float, type(None), _Enum)


class EventStatus(str, ln.types.Enum):
    """Status states for event execution lifecycle."""

    PENDING = "pending"
    PROCESSING = "processing"
    COMPLETED = "completed"
    FAILED = "failed"
    SKIPPED = "skipped"
    CANCELLED = "cancelled"
    ABORTED = "aborted"


# How many groups inside each other are written with their members. `ln.json_dumps` refuses what is nested some hundreds
# of levels deep, and past Python's recursion limit no record would be written at all.
_MAX_GROUPS = 100


def _written(error: BaseException, groups: int = _MAX_GROUPS) -> dict[str, Any]:
    """The name and the message of an error, and those of the errors in a group. Of a group in too many others the
    number of its members is written."""
    written: dict[str, Any] = {"error": type(error).__name__, "message": str(error)}
    if isinstance(error, BaseExceptionGroup):
        if groups:
            written["exceptions"] = [_written(one, groups - 1) for one in error.exceptions]
        else:
            written["nested_count"] = len(error.exceptions)
    return written


class Execution:
    """Mutable execution state for an event (status, duration, response, error)."""

    __slots__ = ("status", "duration", "response", "error", "retryable")

    def __init__(
        self,
        duration: float | None | UnsetType = Unset,
        response: Any = None,
        status: EventStatus = EventStatus.PENDING,
        error: str | BaseException | None = None,
        retryable: bool | None | UnsetType = Unset,
    ) -> None:
        self.status = status
        self.duration = duration
        self.response = response
        self.error = error
        self.retryable = retryable

    def __str__(self) -> str:
        dur = self.duration if not_sentinel(self.duration) else "<unset>"
        retry = self.retryable if not_sentinel(self.retryable) else "<unset>"
        return (
            f"Execution(status={self.status.value}, duration={dur}, "
            f"response={self.response}, error={self.error}, "
            f"retryable={retry})"
        )

    def to_dict(self) -> dict:
        res_ = Unset
        json_serializable = True

        if not isinstance(self.response, _SIMPLE_TYPE):
            json_serializable = False
            try:
                ln.json_dumps(self.response)
                res_ = self.response
                json_serializable = True
            except Exception:
                with contextlib.suppress(Exception):
                    d_ = to_dict(
                        self.response,
                        recursive=True,
                        recursive_python_only=False,
                        use_enum_values=True,
                    )
                    ln.json_dumps(d_)
                    res_ = d_
                    json_serializable = True

        if res_ is Unset and not json_serializable:
            res_ = "<unserializable>"

        return {
            "status": self.status.value,
            "duration": self.duration if not_sentinel(self.duration) else None,
            "response": res_ if not_sentinel(res_) else self.response,
            "error": _written(self.error) if isinstance(self.error, BaseException) else self.error,
            "retryable": self.retryable if not_sentinel(self.retryable) else None,
        }
