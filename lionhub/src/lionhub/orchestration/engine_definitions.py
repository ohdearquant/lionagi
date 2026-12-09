# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Engine kind registry, class loader and export root shared by the engine command and Studio.

This module imports no command module, so the `li engine` command, the Studio launch
service and the Studio workflow compiler can use it without importing one another.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from lionagi._paths import LIONAGI_HOME
from lionagi.libs.path_safety import contain_relative_path
from lionagi.ln import import_module

# ── Engine kind registry ───────────────────────────────────────────────────
# Maps the CLI kind name to the class import path and the main positional
# argument name and help text.  Adding a new kind means adding one entry here.

KIND_META: dict[str, dict[str, Any]] = {
    "research": {
        "cls_path": ("lionhub.orchestration.engines", "ResearchEngine"),
        "pos_arg": "topic",
        "pos_help": "Research topic or question.",
        "preset_options": {},
    },
    "review": {
        "cls_path": ("lionhub.orchestration.engines", "ReviewEngine"),
        "pos_arg": "artifact",
        "pos_help": "Artifact text or path to review.",
        "preset_options": {},
    },
    "coding": {
        "cls_path": ("lionhub.orchestration.engines", "CodingEngine"),
        "pos_arg": "spec",
        "pos_help": "Coding specification (natural-language or JSON string).",
        "preset_options": {
            "test_cmd": {"type": "string", "required": True},
            "export_dir": {"type": "string", "required": False},
        },
    },
    "hypothesis": {
        "cls_path": ("lionhub.orchestration.engines", "HypothesisEngine"),
        "pos_arg": "findings",
        "pos_help": "Research findings or background text for hypothesis generation.",
        "preset_options": {"export_dir": {"type": "string", "required": False}},
    },
    "planning": {
        "cls_path": ("lionhub.orchestration.engines", "PlanningEngine"),
        "pos_arg": "prompt",
        "pos_help": "Goal or task description to plan and execute.",
        "preset_options": {},
    },
}


def _is_registered_engine_kind(kind: object) -> bool:
    """Return whether a value names a currently registered engine kind."""
    if not isinstance(kind, str):
        return False
    try:
        return kind in KIND_META
    except TypeError:
        return False


def import_engine_class(module: str, name: str) -> type:
    mod = import_module(module)
    return getattr(mod, name)


# A preset's or workflow node's export_dir names a directory relative to this root.
ENGINE_EXPORT_ROOT = Path(
    os.environ.get(
        "LIONAGI_STUDIO_ENGINE_EXPORT_ROOT", (LIONAGI_HOME / "engine-exports").absolute()
    )
)


def resolve_engine_export_dir(value: str, root: Path | None = None) -> str:
    """Resolve an export_dir option to a directory inside the engine export root.

    *root* defaults to ``ENGINE_EXPORT_ROOT``. Saving a preset, compiling a workflow
    and launching a saved preset all resolve the option here, so they accept the same
    values and write to the same directory. Raises ValueError for a value that is not
    a relative path inside the root, or that names something other than a directory.
    """
    try:
        base = (ENGINE_EXPORT_ROOT if root is None else root).expanduser()
        if not base.is_absolute():
            raise ValueError("the configured root must be absolute")
        target = contain_relative_path(value, base, "options.export_dir")
        if target.exists() and not target.is_dir():
            raise ValueError("the export destination is not a directory")
        return str(target)
    except (ValueError, OSError, RuntimeError):
        raise ValueError(
            "options.export_dir must name a directory inside the Studio export root"
        ) from None
