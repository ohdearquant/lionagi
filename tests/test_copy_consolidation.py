# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Value copies outside ln go through lionagi.ln.copy."""

from __future__ import annotations

import ast
from pathlib import Path


def test_stdlib_copy_imports_stay_at_the_shared_or_memo_aware_boundary():
    root = Path(__file__).resolve().parents[1]
    violations = []
    for source in sorted((root / "lionagi").rglob("*.py")):
        relative = source.relative_to(root).as_posix()
        if relative.startswith("lionagi/ln/"):
            continue
        if relative.startswith("lionagi/runtime/"):
            # The runtime imports nothing of lionagi outside itself (ADR-0147 Amendment 1 A1,
            # tests/runtime/test_dependence.py), so it copies with the standard library.
            continue
        tree = ast.parse(source.read_text(encoding="utf-8"), filename=str(source))
        for node in ast.walk(tree):
            direct = (
                isinstance(node, ast.Import) and any(alias.name == "copy" for alias in node.names)
            ) or (isinstance(node, ast.ImportFrom) and node.module == "copy")
            if direct:
                violations.append(f"{relative}:{node.lineno}")
    assert not violations, "Use lionagi.ln.copy for value copies: " + ", ".join(violations)
