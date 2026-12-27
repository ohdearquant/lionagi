# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Path safety primitives for workspace containment, traversal prevention, and symlink escape detection."""

from __future__ import annotations

import re
from pathlib import Path

_BARE_NAME_RE = re.compile(r"^[A-Za-z0-9_-]+$")


def has_traversal(p: Path) -> bool:
    """True if path contains '..' components."""
    return ".." in p.parts


def contain_and_resolve(path: str | Path, root: Path) -> Path:
    """Resolve path under root; raise ValueError if it escapes."""
    root_resolved = root.resolve()
    resolved = (root / path).resolve()
    try:
        resolved.relative_to(root_resolved)
    except ValueError:
        raise ValueError(
            f"Workspace path escapes repository bounds. "
            f"Repository: {root_resolved}, Workspace: {resolved}"
        ) from None
    return resolved


def validate_bare_name(name: str, label: str = "name") -> str:
    """Validate bare identifier [A-Za-z0-9_-]; rejects empty, separators, dots, globs. Raises ValueError."""
    if not name or not _BARE_NAME_RE.match(name):
        raise ValueError(
            f"invalid {label} {name!r}: must be a bare identifier "
            "(ASCII letters, digits, underscores, hyphens only — no path "
            "separators, '.', '..', leading dots, or glob characters)"
        )
    return name
