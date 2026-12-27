# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""lionagi imports none of the packages that are built on it."""

import ast
from pathlib import Path

import lionagi

BUILT_ON_IT = {"lionhub", "lionagi_studio"}


def _imported(source: str) -> set[str]:
    names = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            names |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom) and not node.level:
            names.add(node.module)
        elif isinstance(node, ast.Call) and node.args:
            called = ast.unparse(node.func).rpartition(".")[2]
            first = node.args[0]
            if called in {"import_module", "__import__", "find_spec"} and isinstance(
                first, ast.Constant
            ):
                names.add(str(first.value))
    return {name.partition(".")[0] for name in names}


def test_each_way_to_import_is_seen():
    for source in (
        "import lionhub.agent",
        "def late():\n    from lionhub.state import db",
        "import importlib\nimportlib.import_module('lionhub.serve')",
    ):
        assert "lionhub" in _imported(source)
    assert "lionhub" not in _imported("from .lionhub import x")


def test_no_module_imports_what_is_built_on_lionagi():
    root = Path(lionagi.__file__).parent
    found = {
        path.relative_to(root).as_posix(): sorted(names)
        for path in root.rglob("*.py")
        if (names := _imported(path.read_text(encoding="utf-8")) & BUILT_ON_IT)
    }
    assert found == {}
