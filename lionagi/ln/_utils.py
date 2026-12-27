# Copyright (c) 2025 - 2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import contextlib
import copy as _copy
import importlib
import importlib.util
import inspect
import re
import types
import uuid
import warnings
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime
from functools import wraps
from pathlib import Path as StdPath
from typing import (
    Annotated,
    Any,
    NamedTuple,
    ParamSpec,
    TypeVar,
    Union,
    get_args,
    get_origin,
)
from uuid import UUID

P = ParamSpec("P")
R = TypeVar("R")
T = TypeVar("T")

__all__ = (
    "async_synchronized",
    "coerce_created_at",
    "copy",
    "create_path",
    "import_module",
    "is_import_installed",
    "is_pydantic_model_class",
    "is_same_dtype",
    "is_union_type",
    "load_type_from_string",
    "now_utc",
    "quick_factory",
    "register_type_prefix",
    "synchronized",
    "to_uuid",
    "union_members",
)


def now_utc() -> datetime:
    return datetime.now(UTC)


def quick_factory(factory: Callable[[], T]) -> Callable[[], T]:
    """``factory`` for the ``default_factory`` of a pydantic ``PrivateAttr``, called at less cost.

    At each construction of a model pydantic inspects the signature of every such factory, to learn
    whether it takes the validated data. For a class or a lambda that costs far more than making the
    lock or the list. The function returned here carries its signature, so there is nothing to work out.
    An empty set, list or dict needs no factory: pydantic copies a mutable default for each instance.
    """

    def make() -> T:
        return factory()

    make.__signature__ = inspect.Signature()  # type: ignore[attr-defined]
    return make


class _SafePath(NamedTuple):
    """Caller-facing spelling paired with the validated resolved candidate.

    Filesystem side effects must act on ``resolved`` (symlink-safe), never
    ``caller_facing`` (redirectable by a symlink swapped in post-validation).
    """

    caller_facing: StdPath
    resolved: StdPath


def _build_safe_path(
    directory: StdPath | str,
    filename: str,
    extension: str | None,
    timestamp: bool,
    time_prefix: bool,
    timestamp_format: str | None,
    random_hash_digits: int,
) -> _SafePath:
    """Symlink-safe path construction for create_path.

    See docs/internals/agent-runtime.md#safe-path-construction for the
    containment/race-safety contract it relies on.
    """
    from lionagi.libs.path_safety import contain_and_resolve

    directory = StdPath(directory)
    is_absolute = directory.is_absolute()

    # Resolve BEFORE filename can redirect directory into a subdirectory;
    # all containment checks validate against this fixed root.
    base_root = directory.resolve()

    def _contained(candidate: StdPath) -> StdPath:
        # contain_and_resolve() is the shared containment predicate (symlink-
        # safe resolve + relative_to); re-raise with this module's historical
        # wording so existing callers matching on message text keep working.
        try:
            return contain_and_resolve(candidate, base_root)
        except ValueError as exc:
            raise ValueError(
                f"Resolved path {candidate.resolve()} escapes base directory "
                f"{base_root}. Refusing to create path."
            ) from exc

    if "/" in filename:
        parts = filename.split("/")
        # Reject '.' or '..' to prevent directory traversal
        for component in parts:
            if component in (".", ".."):
                raise ValueError(
                    f"Filename components must not be '.' or '..'; "
                    f"got component {component!r} in {filename!r}."
                )
        sub_dir, filename = (
            parts[:-1],
            parts[-1],
        )
        directory = directory / "/".join(sub_dir)

    if "\\" in filename:
        raise ValueError("Filename cannot contain directory separators.")

    if filename in (".", ".."):
        raise ValueError(f"Filename must not be '.' or '..'; got {filename!r}.")

    # Both dir and candidate must resolve within base_root (symlink-safe) —
    # the one shared containment predicate, applied twice: once for a
    # slash-redirected directory, once for the final candidate.
    dir_resolved = _contained(directory.resolve())

    if "." in filename:
        name, ext = filename.rsplit(".", 1)
    else:
        name = filename
        ext = extension or ""
    ext = f".{ext.lstrip('.')}" if ext else ""

    if timestamp:
        ts_str = datetime.now().strftime(timestamp_format or "%Y%m%d%H%M%S")
        name = f"{ts_str}_{name}" if time_prefix else f"{name}_{ts_str}"

    if random_hash_digits > 0:
        random_suffix = uuid.uuid4().hex[:random_hash_digits]
        name = f"{name}-{random_suffix}"

    full_name = f"{name}{ext}"
    full_path = dir_resolved / full_name
    resolved_full_path = _contained(full_path.resolve())

    if is_absolute:
        return _SafePath(resolved_full_path, resolved_full_path)
    # directory (possibly extended with a slash-separated filename's subdir
    # component above) still carries the caller's relative representation.
    return _SafePath(directory / full_name, resolved_full_path)


def import_module(
    package_name: str,
    module_name: str | None = None,
    import_name: str | list | None = None,
    *,
    package: str | None = None,
) -> Any:
    """Import a leaf module or its attributes; a list selector returns a list.

    Relative module names use ``package`` as their anchor. Missing package
    attributes retain child-module import fallback. Missing modules preserve
    their original exception; other import errors keep the helper's prefix.
    """
    import sys

    try:
        full_import_path = f"{package_name}.{module_name}" if module_name else package_name
        module = importlib.import_module(full_import_path, package=package)
        if import_name is None:
            return module

        def _resolve(name: str) -> Any:
            try:
                return getattr(module, name)
            except AttributeError as exc:
                missing_attribute = exc

            if not hasattr(module, "__path__"):
                raise missing_attribute

            child_name = f"{module.__name__}.{name}"
            try:
                importlib.import_module(child_name)
            except ModuleNotFoundError as exc:
                if exc.name != child_name or sys.modules.get(child_name, module) is None:
                    raise
            else:
                return getattr(module, name)
            raise missing_attribute

        if isinstance(import_name, list):
            return [_resolve(name) for name in import_name]
        return _resolve(import_name)
    except ModuleNotFoundError:
        raise
    except ImportError as e:
        raise ImportError(f"Failed to import module {full_import_path}: {e}") from e


def is_import_installed(package_name: str) -> bool:
    return importlib.util.find_spec(package_name) is not None


# Dynamic type loading

_TYPE_CACHE: dict[str, type] = {}

_DEFAULT_ALLOWED_PREFIXES: frozenset[str] = frozenset({"lionagi."})
_ALLOWED_MODULE_PREFIXES: set[str] = set(_DEFAULT_ALLOWED_PREFIXES)


def register_type_prefix(prefix: str) -> None:
    """Register module prefix for dynamic type loading allowlist."""
    if not prefix.endswith("."):
        raise ValueError(f"Prefix must end with '.': {prefix}")
    _ALLOWED_MODULE_PREFIXES.add(prefix)


def load_type_from_string(type_str: str) -> type:
    """Load type from fully qualified path; only allowlisted prefixes."""
    if type_str in _TYPE_CACHE:
        return _TYPE_CACHE[type_str]

    if not isinstance(type_str, str):
        raise ValueError(f"Expected string, got {type(type_str)}")

    if "." not in type_str:
        raise ValueError(f"Invalid type path (no module): {type_str}")

    if not any(type_str.startswith(prefix) for prefix in _ALLOWED_MODULE_PREFIXES):
        raise ValueError(
            f"Module '{type_str}' not in allowed prefixes: {sorted(_ALLOWED_MODULE_PREFIXES)}"
        )

    try:
        module_path, class_name = type_str.rsplit(".", 1)
        module = importlib.import_module(module_path)
        if module is None:
            raise ImportError(f"Module '{module_path}' not found")

        type_class = getattr(module, class_name)
        if not isinstance(type_class, type):
            raise ValueError(f"'{type_str}' is not a type")

        _TYPE_CACHE[type_str] = type_class
        return type_class

    except (ValueError, ImportError, AttributeError) as e:
        raise ValueError(f"Failed to load type '{type_str}': {e}") from e


# Type extraction


# UUID / datetime coercion


def to_uuid(value: Any) -> UUID:
    warnings.warn(
        "lionagi.ln.to_uuid is deprecated. For raw UUID/string values, use "
        "lionagi.protocols.ids.to_uuid instead; for generic objects (an "
        "Observable-like object with an .id attribute), use "
        "lionagi.protocols.ids.canonical_id instead. The two are not "
        "equivalent replacements.",
        DeprecationWarning,
        stacklevel=2,
    )
    if isinstance(value, UUID):
        return value
    if isinstance(value, str):
        return UUID(value)
    if hasattr(value, "id"):
        v = value.id
        if isinstance(v, UUID):
            return v
        if isinstance(v, str):
            return UUID(v)
    raise ValueError("Cannot get ID from item.")


def coerce_created_at(v: Any) -> datetime:
    """Coerce value to UTC-aware datetime (datetime, timestamp, or ISO string)."""
    if isinstance(v, bool):
        raise ValueError("Expected datetime/timestamp/string, got bool")
    if isinstance(v, datetime):
        return v.replace(tzinfo=UTC) if v.tzinfo is None else v

    if isinstance(v, int | float):
        return datetime.fromtimestamp(v, tz=UTC)

    if isinstance(v, str):
        with contextlib.suppress(ValueError, OverflowError, OSError):
            return datetime.fromtimestamp(float(v), tz=UTC)
        with contextlib.suppress(ValueError):
            iso = v[:-1] + "+00:00" if v.endswith(("Z", "z")) else v
            # Python 3.10 accepts only 3 or 6 fractional digits. Match newer
            # parsers by padding or truncating seconds to microsecond precision.
            iso = re.sub(
                r"(\d{2}:\d{2}:\d{2})\.(\d+)",
                lambda match: match[1] + "." + (match[2] + "000000")[:6],
                iso,
            )
            parsed = datetime.fromisoformat(iso)
            return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed
        raise ValueError(f"String '{v}' is neither timestamp nor ISO format")

    raise ValueError(f"Expected datetime/timestamp/string, got {type(v).__name__}")


# Synchronization decorators


def synchronized(func: Callable[P, R]) -> Callable[P, R]:
    """Thread-safe method decorator; requires ``self._lock``."""

    @wraps(func)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        self = args[0]
        with self._lock:
            return func(*args, **kwargs)

    return wrapper


def async_synchronized(
    func: Callable[P, Awaitable[R]],
) -> Callable[P, Awaitable[R]]:
    """Async-safe method decorator; requires ``self._async_lock``.

    If the instance also carries ``self._lock``, acquires both (async lock
    first, then a non-blocking spin on the threading lock) so this mutually
    excludes ``@synchronized`` sync callers. See
    docs/internals/agent-runtime.md#dual-lock-ordering for the deadlock argument.
    """

    @wraps(func)
    async def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        from lionagi.ln.concurrency import sleep

        self = args[0]
        async with self._async_lock:  # type: ignore[attr-defined]
            sync_lock = getattr(self, "_lock", None)
            if sync_lock is None:
                return await func(*args, **kwargs)
            # Spin instead of a blocking acquire so a contended lock held by
            # another thread never stalls the event loop itself.
            while not sync_lock.acquire(blocking=False):
                await sleep(0.0005)
            try:
                return await func(*args, **kwargs)
            finally:
                sync_lock.release()

    return wrapper


def copy(obj: T, /, *, deep: bool = True, num: int = 1) -> T | list[T]:
    if num < 1:
        raise ValueError("Number of copies must be at least 1")
    copy_func = _copy.deepcopy if deep else _copy.copy
    return [copy_func(obj) for _ in range(num)] if num > 1 else copy_func(obj)


def is_same_dtype(
    input_: list[T] | dict[Any, T],
    dtype: type | None = None,
    return_dtype: bool = False,
) -> bool | tuple[bool, type | None]:
    if not input_:
        return (True, None) if return_dtype else True

    if isinstance(input_, Mapping):
        values_iter = iter(input_.values())
        first_val = next(values_iter, None)
        if dtype is None:
            dtype = type(first_val) if first_val is not None else None
        result = (dtype is None or isinstance(first_val, dtype)) and all(
            isinstance(v, dtype) for v in values_iter
        )
    else:
        first_val = input_[0]
        if dtype is None:
            dtype = type(first_val) if first_val is not None else None
        result = all(isinstance(e, dtype) for e in input_)

    return (result, dtype) if return_dtype else result


def is_pydantic_model_class(tp: Any) -> bool:
    """Return whether tp is a Pydantic model class, rather than an instance."""
    try:
        if not isinstance(tp, type):
            return False
        from pydantic import BaseModel

        return issubclass(tp, BaseModel)
    except TypeError:
        return False


def is_union_type(tp) -> bool:
    """True for typing.Union[...] and PEP 604 unions (A | B)."""
    origin = get_origin(tp)
    return origin is Union or origin is getattr(types, "UnionType", object())


_NoneType = type(None)
_PEP604UnionType = getattr(types, "UnionType", None)


def _unwrap_annotated(tp):
    while get_origin(tp) is Annotated:
        tp = get_args(tp)[0]
    return tp


def union_members(
    tp, *, unwrap_annotated: bool = True, drop_none: bool = False
) -> tuple[type, ...]:
    """Return member types of a Union (typing.Union or A|B). Empty tuple if not a Union."""
    tp = _unwrap_annotated(tp) if unwrap_annotated else tp
    origin = get_origin(tp)
    if origin is not Union and origin is not _PEP604UnionType:
        return ()
    members = get_args(tp)
    if unwrap_annotated:
        members = tuple(_unwrap_annotated(m) for m in members)
    if drop_none:
        members = tuple(m for m in members if m is not _NoneType)
    return members


def create_path(
    directory: StdPath | str,
    filename: str,
    extension: str | None = None,
    timestamp: bool = False,
    dir_exist_ok: bool = True,
    file_exist_ok: bool = False,
    time_prefix: bool = False,
    timestamp_format: str | None = None,
    random_hash_digits: int = 0,
) -> StdPath:
    """Generate a file path under directory with optional timestamp and random suffix.

    Shares symlink-safe traversal/containment validation with _build_safe_path;
    see docs/internals/agent-runtime.md#safe-path-construction.
    """
    safe_path = _build_safe_path(
        StdPath(directory),
        filename,
        extension,
        timestamp,
        time_prefix,
        timestamp_format,
        random_hash_digits,
    )

    # mkdir and the existence check act on the validated resolved candidate,
    # never on the caller-facing (possibly relative, symlink-redirectable)
    # spelling — see _SafePath.
    safe_path.resolved.parent.mkdir(parents=True, exist_ok=dir_exist_ok)
    if safe_path.resolved.exists() and not file_exist_ok:
        raise FileExistsError(
            f"File {safe_path.caller_facing} already exists and file_exist_ok is False."
        )

    return safe_path.caller_facing
