# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""lionagi 2.0 has no ``Pile`` and no ``Progression`` (ADR-0162, Amendment 2).

A graph keeps its nodes and edges in dicts by id, a logger keeps a tuple, and a
conversation keeps tuples; the two classes stay in lionagi 1.x.
"""

import ast
import importlib
from pathlib import Path

import pytest

import lionagi

PACKAGE = Path(lionagi.__file__).resolve().parent
GONE = ("Pile", "Progression")
GONE_MODULES = ("lionagi.protocols.generic.pile", "lionagi.protocols.generic.progression")


def _imports(tree: ast.AST):
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            yield node.module or "", [alias.name for alias in node.names]
        elif isinstance(node, ast.Import):
            for alias in node.names:
                yield alias.name, []


def _found(source: str, where: str) -> list[str]:
    return [
        f"{where}: {module} {names}"
        for module, names in _imports(ast.parse(source))
        if module in GONE_MODULES or any(name in GONE for name in names)
    ]


def test_no_module_of_lionagi_imports_pile_or_progression():
    files = sorted(PACKAGE.rglob("*.py"))
    assert len(files) > 100, files
    found = []
    for path in files:
        found += _found(path.read_text(encoding="utf-8"), str(path.relative_to(PACKAGE.parent)))
    assert found == []


@pytest.mark.parametrize(
    "source",
    [
        "from lionagi.protocols.generic import Pile\n",
        "from lionagi import Progression\n",
        "import lionagi.protocols.generic.pile\n",
        "if TYPE_CHECKING:\n    from lionagi.protocols.generic.progression import Ordered\n",
    ],
)
def test_the_scan_finds_each_way_of_importing_them(source):
    assert _found(source, "probe")


@pytest.mark.parametrize("name", GONE)
@pytest.mark.parametrize("module", ["lionagi", "lionagi.protocols.generic"])
def test_importing_pile_or_progression_raises_import_error(module, name):
    with pytest.raises(ImportError):
        exec(f"from {module} import {name}", {})


@pytest.mark.parametrize("module", GONE_MODULES)
def test_their_modules_are_gone(module):
    with pytest.raises(ModuleNotFoundError):
        importlib.import_module(module)
