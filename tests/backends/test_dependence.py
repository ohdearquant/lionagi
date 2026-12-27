"""The backends stand beside the runtime (lionagi ADR-0157 D1): importing lionagi loads none of them,
no module of them imports lionagi outside `lionagi.runtime` and `lionagi.backends`, or khive, however
deep the import sits, and the runtime imports nothing from them."""

import ast
import os
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
BACKENDS = REPO / "lionagi" / "backends"
RUNTIME = REPO / "lionagi" / "runtime"

_LOADED = """\
import sys
import lionagi
import lionagi.runtime
print(sorted(n for n in sys.modules if n == "lionagi.backends" or n.startswith("lionagi.backends.")))
import lionagi.backends
print("lionagi.backends" in sys.modules)
"""

_WHOLE = """\
import importlib, pkgutil, sys
import lionagi
before = set(sys.modules)
import lionagi.backends as backends
names = sorted(m.name for m in pkgutil.walk_packages(backends.__path__, "lionagi.backends."))
for name in names:
    importlib.import_module(name)
print(names)
new = set(sys.modules) - before
print(sorted(n for n in new if "khive" in n or n == "hub" or n.startswith("hub.")
             or (n.startswith("lionagi.") and not n.startswith(("lionagi.runtime", "lionagi.backends")))))
"""


def _probe(source: str) -> list[str]:
    env = {**os.environ, "PYTHONPATH": str(REPO)}
    done = subprocess.run(
        [sys.executable, "-c", source], capture_output=True, text=True, cwd=REPO, env=env
    )
    assert done.returncode == 0, done.stderr
    return done.stdout.splitlines()


def test_importing_lionagi_or_the_runtime_loads_no_backend():
    before, after = _probe(_LOADED)
    assert before == "[]"
    assert after == "True"  # the same reading sees the backends once they are imported


def test_the_backends_import_whole_and_load_nothing_outside_them_and_the_runtime():
    names, loaded = _probe(_WHOLE)
    assert "'lionagi.backends.anthropic'" in names and "'lionagi.backends.openrouter'" in names
    assert loaded == "[]"


def _named(source: str, package: str) -> list[str]:
    """Every module an import statement of `source` names, at any depth; `package` resolves a
    relative import."""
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
    return named


def _under(name: str, *roots: str) -> bool:
    return any(name == r or name.startswith(r + ".") for r in roots)


def _outside(source: str, package: str) -> list[str]:
    """The named modules a backend may not import: lionagi beyond the runtime and the backends, the
    hub, or khive."""
    return [
        n
        for n in _named(source, package)
        if "khive" in n
        or _under(n, "hub")
        or (_under(n, "lionagi") and not _under(n, "lionagi.runtime", "lionagi.backends"))
    ]


def _tree(root: Path, package: str) -> dict[str, list[str]]:
    files = sorted(root.rglob("*.py"))
    return {
        f.relative_to(root).as_posix(): _named(
            f.read_text(), ".".join((package, *f.relative_to(root).parent.parts))
        )
        for f in files
    }


def test_no_import_statement_of_a_backend_reaches_outside_however_deep():
    planted = (
        "def later():\n"
        "    if True:\n"
        "        from lionagi.service import iModel\n"
        "        from .. import protocols\n"
        "        from .markup import normalize\n"
        "        from lionagi.runtime.actor import Reply\n"
        "        import khive\n"
    )
    # the reading finds each at any depth, and an import of the runtime or a backend is none of them
    assert sorted(_outside(planted, "lionagi.backends")) == [
        "khive",
        "lionagi.protocols",
        "lionagi.service",
    ]
    files = sorted(BACKENDS.rglob("*.py"))
    assert {"anthropic.py", "openrouter.py", "markup.py"} <= {f.name for f in files}
    found = {
        f.relative_to(BACKENDS).as_posix(): _outside(
            f.read_text(), ".".join(("lionagi", "backends", *f.relative_to(BACKENDS).parent.parts))
        )
        for f in files
    }
    assert found == {name: [] for name in found}


def test_the_runtime_imports_nothing_from_the_backends():
    planted = (
        "def later():\n"
        "    from lionagi.backends.markup import normalize\n"
        "    from ..backends import Anthropic\n"
        "    from .actor import Reply\n"
    )
    # absolute and relative, at any depth, and an import inside the runtime is neither
    assert [n for n in _named(planted, "lionagi.runtime") if _under(n, "lionagi.backends")] == [
        "lionagi.backends.markup",
        "lionagi.backends",
    ]
    found = {
        name: [n for n in named if _under(n, "lionagi.backends")]
        for name, named in _tree(RUNTIME, "lionagi.runtime").items()
    }
    assert "actor.py" in found
    assert found == {name: [] for name in found}
