"""The runtime stands apart from the rest of lionagi (lionagi ADR-0147 Amendment 1 A1): importing
lionagi loads none of it, and no module of it imports lionagi outside `lionagi.runtime`, or khive,
however deep the import sits."""

import ast
import os
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
RUNTIME = REPO / "lionagi" / "runtime"

_LOADED = """\
import sys
import lionagi
print(sorted(n for n in sys.modules if n == "lionagi.runtime" or n.startswith("lionagi.runtime.")))
import lionagi.runtime
print("lionagi.runtime" in sys.modules)
"""

_WHOLE = """\
import importlib, pkgutil, sys
import lionagi
before = set(sys.modules)
import lionagi.runtime as runtime
names = sorted(m.name for m in pkgutil.walk_packages(runtime.__path__, "lionagi.runtime."))
for name in names:
    importlib.import_module(name)
print(names)
new = set(sys.modules) - before
print(sorted(n for n in new if "khive" in n or n == "hub" or n.startswith("hub.")
             or (n.startswith("lionagi.") and not n.startswith("lionagi.runtime"))))
"""


def _probe(source: str) -> list[str]:
    env = {**os.environ, "PYTHONPATH": str(REPO)}
    done = subprocess.run(
        [sys.executable, "-c", source], capture_output=True, text=True, cwd=REPO, env=env
    )
    assert done.returncode == 0, done.stderr
    return done.stdout.splitlines()


def test_importing_lionagi_loads_no_module_of_the_runtime():
    before, after = _probe(_LOADED)
    assert before == "[]"
    assert after == "True"  # the same reading sees the runtime once it is imported


def test_the_runtime_imports_whole_and_loads_nothing_outside_it():
    names, loaded = _probe(_WHOLE)
    assert "'lionagi.runtime.actor'" in names and "'lionagi.runtime.flow.driver'" in names
    assert loaded == "[]"


def _outside(source: str, package: str) -> list[str]:
    """Every module an import statement of `source` names, at any depth, that is outside the runtime:
    lionagi beyond `lionagi.runtime`, the hub, or khive. `package` resolves a relative import."""
    parts = package.split(".")
    named: list[str] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            named += [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom) and node.level:
            base = ".".join(parts[: len(parts) - node.level + 1])
            if node.module:
                named.append(f"{base}.{node.module}")
            else:
                named += [f"{base}.{a.name}" for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            named.append(node.module or "")

    def out(n: str) -> bool:
        inside = n == "lionagi.runtime" or n.startswith("lionagi.runtime.")
        lionagi = n == "lionagi" or n.startswith("lionagi.")
        return "khive" in n or n == "hub" or n.startswith("hub.") or (lionagi and not inside)

    return [n for n in named if out(n)]


def test_no_import_statement_of_the_runtime_reaches_outside_it_however_deep():
    planted = (
        "def later():\n"
        "    if True:\n"
        "        from lionagi.conversation import Branch\n"
        "        from .. import protocols\n"
        "        from .flow import run_flow\n"
        "        import khive\n"
    )
    # the reading finds each at any depth, and an import inside the runtime is none of them
    assert sorted(_outside(planted, "lionagi.runtime")) == [
        "khive",
        "lionagi.conversation",
        "lionagi.protocols",
    ]
    files = sorted(RUNTIME.rglob("*.py"))
    assert {"actor.py", "runstore.py", "driver.py", "chat.py"} <= {f.name for f in files}
    found = {}
    for f in files:
        package = ".".join(("lionagi", "runtime", *f.relative_to(RUNTIME).parent.parts))
        found[f.relative_to(RUNTIME).as_posix()] = _outside(f.read_text(), package)
    assert found == {name: [] for name in found}
