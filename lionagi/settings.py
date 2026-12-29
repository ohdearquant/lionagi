# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""The settings readers that packages built on lionagi import.

The user and project settings files, the project search and its refusals, and the merge
every reader shares. Each name is read from :mod:`lionagi._settings` when it is looked up,
so there is one implementation, and replacing a name there replaces it here too.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from lionagi._settings import (
        LionagiHomeNotAbsoluteError,
        SettingsLocationError,
        check_project_settings_file,
        find_project_settings_file,
        load_global_settings_layer,
        load_project_settings_layer,
        load_settings,
        merge_settings_layers,
        project_search_dirs,
        project_search_root,
        settings_layers,
        user_settings_path,
    )

__all__ = (
    "LionagiHomeNotAbsoluteError",
    "SettingsLocationError",
    "check_project_settings_file",
    "find_project_settings_file",
    "load_global_settings_layer",
    "load_project_settings_layer",
    "load_settings",
    "merge_settings_layers",
    "project_search_dirs",
    "project_search_root",
    "settings_layers",
    "user_settings_path",
)


def __getattr__(name: str) -> Any:
    if name in __all__:
        from lionagi import _settings

        return getattr(_settings, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted({*globals(), *__all__})


from lionagi._removed import module_leaves  # noqa: E402

module_leaves(__name__)
del module_leaves
