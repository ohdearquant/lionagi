# Copyright (c) 2025 - 2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from ._cache import BoundedLRUCache
from ._hash import (
    GENESIS_HASH,
    MAX_HASH_INPUT_BYTES,
    HashAlgorithm,
    compute_chain_hash,
    compute_hash,
    hash_fd,
    hash_file,
    hash_obj,
)
from ._json_dump import (
    get_orjson_default,
    json_dumpb,
    json_dumps,
    json_lines_iter,
    make_options,
    raise_if_non_finite,
)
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
    fuzzy_validate_pydantic,
    string_similarity,
    to_dict,
)
from .types import (
    CommonMeta,
    DataClass,
    DuplicateRegistryKeyError,
    DuplicateRegistryOwnerError,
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
    Registry,
    RegistryCompositionError,
    RegistryEntry,
    RegistryFragment,
    RegistryOverride,
    RegistryOverrideRule,
    RegistryRecord,
    RegistrySource,
    RegistryValueError,
    RoleFilter,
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
    all_of,
    as_filter,
    is_sentinel,
    not_sentinel,
    resolve_path,
)

# Deferred off the cold `import lionagi` path: `.concurrency` (and `_utils`/`_proc`,
# which import anyio at module scope) and `_async_call`/`_to_list` (measured as the
# two most expensive submodules at import time). Resolved lazily via __getattr__,
# same registry-based convention as lazy_import() uses elsewhere in the package.
_LAZY_MAP: dict[str, tuple[str, str | None]] = {
    # ._async_call
    "AlcallParams": ("_async_call", "AlcallParams"),
    "BcallParams": ("_async_call", "BcallParams"),
    "alcall": ("_async_call", "alcall"),
    "bcall": ("_async_call", "bcall"),
    # ._to_list
    "ToListParams": ("_to_list", "ToListParams"),
    "to_list": ("_to_list", "to_list"),
    # ._utils (imports anyio.Path at module scope)
    "acreate_path": ("_utils", "acreate_path"),
    "async_synchronized": ("_utils", "async_synchronized"),
    "coerce_created_at": ("_utils", "coerce_created_at"),
    "copy": ("_utils", "copy"),
    "create_path": ("_utils", "create_path"),
    "extract_types": ("_utils", "extract_types"),
    "get_bins": ("_utils", "get_bins"),
    "import_module": ("_utils", "import_module"),
    "is_import_installed": ("_utils", "is_import_installed"),
    "is_pydantic_model_class": ("_utils", "is_pydantic_model_class"),
    "is_same_dtype": ("_utils", "is_same_dtype"),
    "is_union_type": ("_utils", "is_union_type"),
    "load_type_from_string": ("_utils", "load_type_from_string"),
    "now_utc": ("_utils", "now_utc"),
    "parse_duration": ("_utils", "parse_duration"),
    "register_type_prefix": ("_utils", "register_type_prefix"),
    "short_id": ("_utils", "short_id"),
    "synchronized": ("_utils", "synchronized"),
    "to_uuid": ("_utils", "to_uuid"),
    "union_members": ("_utils", "union_members"),
    "unwrap_optional": ("_utils", "unwrap_optional"),
    # ._proc (imports .concurrency at module scope)
    "capture_group_witnesses": ("_proc", "capture_group_witnesses"),
    "observe_process_group_leader": ("_proc", "observe_process_group_leader"),
    "prepare_process_group_env": ("_proc", "prepare_process_group_env"),
    "terminate_process_group": ("_proc", "terminate_process_group"),
    "aterminate_process_group": ("_proc", "aterminate_process_group"),
    # .concurrency (imports anyio)
    "bounded_map": ("concurrency", "bounded_map"),
    "create_task_group": ("concurrency", "create_task_group"),
    "fail_after": ("concurrency", "fail_after"),
    "fail_at": ("concurrency", "fail_at"),
    "gather": ("concurrency", "gather"),
    "get_cancelled_exc_class": ("concurrency", "get_cancelled_exc_class"),
    "is_cancelled": ("concurrency", "is_cancelled"),
    "is_coro_func": ("concurrency", "is_coro_func"),
    "move_on_after": ("concurrency", "move_on_after"),
    "move_on_at": ("concurrency", "move_on_at"),
    "race": ("concurrency", "race"),
    "retry": ("concurrency", "retry"),
}
# 2.0.0 does not have these. They are not kept in this module once read, so each program that takes one is told.
_LEAVING = frozenset(name for name, (module, _) in _LAZY_MAP.items() if module == "_proc")


def __getattr__(name: str):
    if name == "concurrency":
        import importlib

        # `from . import concurrency` would ask this function for the name again, without end.
        return importlib.import_module(f"{__name__}.concurrency")
    if name in _LEAVING:
        from lionagi._removed import warn_removed_name

        from . import _proc

        warn_removed_name("process-group", name=name)
        return getattr(_proc, name)
    if (
        name == "hash_dict"
    ):  # not kept in the module, so the module says it each time a program reads it
        from ._hash import hash_dict

        return hash_dict
    return lazy_import(name, _LAZY_MAP, __name__, globals())


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__) | {"concurrency"})


__all__ = (
    "alcall",
    "bcall",
    "BoundedLRUCache",
    "GENESIS_HASH",
    "HashAlgorithm",
    "MAX_HASH_INPUT_BYTES",
    "compute_chain_hash",
    "compute_hash",
    "hash_dict",
    "hash_fd",
    "hash_file",
    "hash_obj",
    "get_orjson_default",
    "json_dumps",
    "json_loads",
    "JSONDecodeError",
    "make_options",
    "json_dumpb",
    "json_lines_iter",
    "raise_if_non_finite",
    "lcall",
    "to_list",
    "acreate_path",
    "async_synchronized",
    "coerce_created_at",
    "copy",
    "create_path",
    "extract_types",
    "get_bins",
    "import_module",
    "is_import_installed",
    "is_pydantic_model_class",
    "is_same_dtype",
    "is_union_type",
    "load_type_from_string",
    "now_utc",
    "parse_duration",
    "register_type_prefix",
    "short_id",
    "synchronized",
    "to_uuid",
    "union_members",
    "unwrap_optional",
    "bounded_map",
    "create_task_group",
    "fail_after",
    "fail_at",
    "gather",
    "get_cancelled_exc_class",
    "is_cancelled",
    "is_coro_func",
    "move_on_after",
    "move_on_at",
    "race",
    "retry",
    "SIMILARITY_TYPE",
    "extract_json",
    "fuzzy_json",
    "fuzzy_match_keys",
    "fuzzy_validate_pydantic",
    "string_similarity",
    "is_sentinel",
    "not_sentinel",
    "to_dict",
    "fuzzy_validate_mapping",
    "AlcallParams",
    "BcallParams",
    "ToListParams",
    "MAX_JSON_INPUT_SIZE",
    "capture_group_witnesses",
    "observe_process_group_leader",
    "prepare_process_group_env",
    "terminate_process_group",
    "aterminate_process_group",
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
    "Registry",
    "RegistryEntry",
    "RegistryFragment",
    "RegistryOverrideRule",
    "RegistrySource",
    "RegistryRecord",
    "RegistryOverride",
    "RegistryCompositionError",
    "DuplicateRegistryOwnerError",
    "DuplicateRegistryKeyError",
    "RegistryValueError",
    "Spec",
    "CommonMeta",
    "Operable",
    "Filter",
    "TypeFilter",
    "SpecFilter",
    "FieldRef",
    "RoleFilter",
    "as_filter",
    "all_of",
    "resolve_path",
    # is_ssrf_safe, lazy_import
    "is_ssrf_safe",
    "LazyInit",
    "lazy_import",
)

from lionagi._removed import module_leaves  # noqa: E402

module_leaves(__name__)
del module_leaves
