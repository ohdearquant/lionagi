# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""The call counter is the only module outside the Run package that imports it."""

import ast
import subprocess
import sys
from pathlib import Path

import lionagi

PACKAGE = Path(lionagi.__file__).resolve().parent
RUNS = PACKAGE / "_runs"


def _imports_of_runs(path: Path) -> list[str]:
    # The package a relative import starts from is the file's own directory.
    package = path.relative_to(PACKAGE.parent).parent.parts
    found = []
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                parent = package[: len(package) - node.level + 1]
                base = ".".join([*parent, base] if base else parent)
            names = [base, *(f"{base}.{alias.name}" for alias in node.names)]
        elif isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        else:
            continue
        found += [
            name for name in names if name == "lionagi._runs" or name.startswith("lionagi._runs.")
        ]
    return found


def test_only_the_call_counter_imports_it_from_outside():
    outside = {
        str(path.relative_to(PACKAGE.parent)): hits
        for path in sorted(PACKAGE.rglob("*.py"))
        if RUNS not in path.parents and (hits := _imports_of_runs(path))
    }
    # The same scan, run inside the package, must see its own imports.
    inside = [hit for path in RUNS.rglob("*.py") for hit in _imports_of_runs(path)]
    assert "lionagi._runs.records.RunRecord" in inside
    assert list(outside) == ["lionagi/operations/_overlap.py"]
    assert set(outside["lionagi/operations/_overlap.py"]) == {
        "lionagi._runs.chat",
        "lionagi._runs.chat.ChatRuns",
    }


def test_importing_the_public_surface_does_not_load_it():
    script = (
        "import sys, lionagi\n"
        "from lionagi import Branch, Session\n"
        "before = sorted(m for m in sys.modules if m.startswith('lionagi._runs'))\n"
        "import lionagi._runs.memory\n"
        "after = 'lionagi._runs.memory' in sys.modules\n"
        "print(before, after, hasattr(lionagi, 'InMemoryRunRepository'))\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, timeout=120, check=True
    )
    assert result.stdout.strip().splitlines()[-1] == "[] True False"
