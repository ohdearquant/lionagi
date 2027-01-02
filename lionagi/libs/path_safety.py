# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Path safety primitives for workspace containment, traversal prevention, and symlink escape detection."""

from __future__ import annotations

import os
from pathlib import Path


def has_traversal(p: Path) -> bool:
    """True if path contains '..' components."""
    return ".." in p.parts


def contain_and_resolve(path: str | Path, root: Path) -> Path:
    """Resolve path under root; raise ValueError if it escapes."""
    root_resolved = root.resolve()
    # `Path.resolve` raises for a link to itself before Python 3.13. Such a link leads nowhere, and so not outside.
    resolved = Path(os.path.realpath(root / path))
    try:
        resolved.relative_to(root_resolved)
    except ValueError:
        raise ValueError(
            f"Workspace path escapes repository bounds. "
            f"Repository: {root_resolved}, Workspace: {resolved}"
        ) from None
    return resolved
