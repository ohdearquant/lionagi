# Copyright (c) 2025 - 2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from ._cache import BoundedLRUCache
from ._hash import MAX_HASH_INPUT_BYTES, HashAlgorithm, compute_hash, hash_file, hash_obj
from ._json_dump import get_orjson_default, json_dumpb, json_dumps, make_options
from ._json_load import JSONDecodeError, json_loads
from ._lazy_init import LazyInit, lazy_import
from ._list_call import lcall
from ._ssrf import is_ssrf_safe
from .fuzzy import (
    MAX_JSON_INPUT_SIZE,
    SIMILARITY_TYPE,
    extract_json,
    fuzzy_json,
    fuzzy_match_keys,
    fuzzy_validate_mapping,
    string_similarity,
    to_dict,
)
from .types import (
    CommonMeta,
    DataClass,
    Enum,
    FieldRef,
    Filter,
    KeysDict,
    KeysLike,
    MaybeSentinel,
    MaybeUndefined,
    MaybeUnset,
    Meta,
    ModelConfig,
    Operable,
    Params,
    SingletonType,
    Spec,
    SpecFilter,
    T,
    TypeFilter,
    Undefined,
    UndefinedType,
    UnhashableStructuralValueError,
    Unset,
    UnsetType,
    as_filter,
    is_sentinel,
    not_sentinel,
    resolve_path,
)

# Deferred off the cold `import lionagi` path: `.concurrency` (and `_utils`,
# which import anyio at module scope) and `_async_call`/`_to_list` (measured as the
# two most expensive submodules at import time). Resolved lazily via __getattr__,
# same registry-based convention as lazy_import() uses elsewhere in the package.
_LAZY_MAP: dict[str, tuple[str, str | None]] = {
    # ._async_call
    "AlcallParams": ("_async_call", "AlcallParams"),
    "alcall": ("_async_call", "alcall"),
    # ._to_list
    "to_list": ("_to_list", "to_list"),
    # ._utils (imports anyio.Path at module scope)
    "async_synchronized": ("_utils", "async_synchronized"),
    "coerce_created_at": ("_utils", "coerce_created_at"),
    "copy": ("_utils", "copy"),
    "create_path": ("_utils", "create_path"),
    "import_module": ("_utils", "import_module"),
    "is_import_installed": ("_utils", "is_import_installed"),
    "is_pydantic_model_class": ("_utils", "is_pydantic_model_class"),
    "is_same_dtype": ("_utils", "is_same_dtype"),
    "is_union_type": ("_utils", "is_union_type"),
    "load_type_from_string": ("_utils", "load_type_from_string"),
    "now_utc": ("_utils", "now_utc"),
    "register_type_prefix": ("_utils", "register_type_prefix"),
    "synchronized": ("_utils", "synchronized"),
    "to_uuid": ("_utils", "to_uuid"),
    "union_members": ("_utils", "union_members"),
    # .concurrency (imports anyio)
    "create_task_group": ("concurrency", "create_task_group"),
    "fail_after": ("concurrency", "fail_after"),
    "gather": ("concurrency", "gather"),
    "get_cancelled_exc_class": ("concurrency", "get_cancelled_exc_class"),
    "is_cancelled": ("concurrency", "is_cancelled"),
    "is_coro_func": ("concurrency", "is_coro_func"),
    "move_on_after": ("concurrency", "move_on_after"),
}


def __getattr__(name: str):
    if name == "concurrency":
        import importlib

        # `from . import concurrency` would ask this function for the name again, without end.
        return importlib.import_module(f"{__name__}.concurrency")
    return lazy_import(name, _LAZY_MAP, __name__, globals())


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__) | {"concurrency"})


__all__ = (
    "alcall",
    "BoundedLRUCache",
    "HashAlgorithm",
    "MAX_HASH_INPUT_BYTES",
    "compute_hash",
    "hash_file",
    "hash_obj",
    "get_orjson_default",
    "json_dumps",
    "json_loads",
    "JSONDecodeError",
    "make_options",
    "json_dumpb",
    "lcall",
    "to_list",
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
    "register_type_prefix",
    "synchronized",
    "to_uuid",
    "union_members",
    "create_task_group",
    "fail_after",
    "gather",
    "get_cancelled_exc_class",
    "is_cancelled",
    "is_coro_func",
    "move_on_after",
    "SIMILARITY_TYPE",
    "extract_json",
    "fuzzy_json",
    "fuzzy_match_keys",
    "string_similarity",
    "is_sentinel",
    "not_sentinel",
    "to_dict",
    "fuzzy_validate_mapping",
    "AlcallParams",
    "MAX_JSON_INPUT_SIZE",
    # ln.types
    "Undefined",
    "Unset",
    "MaybeUndefined",
    "MaybeUnset",
    "MaybeSentinel",
    "SingletonType",
    "UndefinedType",
    "UnsetType",
    "UnhashableStructuralValueError",
    "ModelConfig",
    "Enum",
    "Params",
    "DataClass",
    "Meta",
    "KeysDict",
    "KeysLike",
    "T",
    "Spec",
    "CommonMeta",
    "Operable",
    "Filter",
    "TypeFilter",
    "SpecFilter",
    "FieldRef",
    "as_filter",
    "resolve_path",
    # is_ssrf_safe, lazy_import
    "is_ssrf_safe",
    "LazyInit",
    "lazy_import",
)
