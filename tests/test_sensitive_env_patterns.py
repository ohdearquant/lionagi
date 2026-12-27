# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""The names that mark an environment variable as sensitive are written in one place."""

from __future__ import annotations

import ast
from pathlib import Path


def test_sensitive_patterns_have_one_literal_owner():
    checkout = Path(__file__).resolve().parents[1]
    owner = checkout / "lionagi/ln/_env.py"
    owner_tree = ast.parse(owner.read_text(encoding="utf-8"))
    definitions = [
        node
        for node in ast.walk(owner_tree)
        if isinstance(node, ast.Assign)
        and any(
            isinstance(target, ast.Name) and target.id == "_SENSITIVE_ENV_PATTERNS"
            for target in node.targets
        )
    ]
    assert len(definitions) == 1
    expression = definitions[0].value
    assert isinstance(expression, ast.Call) and isinstance(expression.func, ast.Name)
    assert expression.func.id == "frozenset" and len(expression.args) == 1
    canonical = set(ast.literal_eval(expression.args[0]))
    assert canonical
    catalogs = []
    assignments = []
    for path in sorted((checkout / "lionagi").rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign) and any(
                isinstance(target, ast.Name) and target.id == "_SENSITIVE_ENV_PATTERNS"
                for target in node.targets
            ):
                assignments.append(path.relative_to(checkout).as_posix())
            if not (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "frozenset"
                and len(node.args) == 1
                and isinstance(node.args[0], (ast.Set, ast.Tuple, ast.List))
                and all(
                    isinstance(item, ast.Constant) and isinstance(item.value, str)
                    for item in node.args[0].elts
                )
            ):
                continue
            if set(ast.literal_eval(node.args[0])) == canonical:
                catalogs.append(path.relative_to(checkout).as_posix())
    assert assignments == ["lionagi/ln/_env.py"]
    assert catalogs == ["lionagi/ln/_env.py"], (
        "the sensitive pattern catalog must have one literal owner"
    )
