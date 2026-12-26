"""The handlers stand beside the runtime as the backends do (lionagi ADR-0157 Amendment 3):
importing lionagi or the runtime loads none of them, no module of them imports lionagi outside
`lionagi.runtime` and `lionagi.handlers`, or khive, however deep the import sits, and neither the
runtime nor a backend imports them."""

import os
import subprocess
import sys
from pathlib import Path

from tests.backends.test_dependence import _named, _tree, _under

REPO = Path(__file__).resolve().parents[2]
HANDLERS = REPO / "lionagi" / "handlers"

_LOADED = """\
import sys
import lionagi
import lionagi.runtime
print(sorted(n for n in sys.modules if n == "lionagi.handlers" or n.startswith("lionagi.handlers.")))
import lionagi.handlers
print("lionagi.handlers" in sys.modules)
"""

_WHOLE = """\
import importlib, pkgutil, sys
import lionagi
before = set(sys.modules)
import lionagi.handlers as handlers
names = sorted(m.name for m in pkgutil.walk_packages(handlers.__path__, "lionagi.handlers."))
for name in names:
    importlib.import_module(name)
print(names)
new = set(sys.modules) - before
print(sorted(n for n in new if "khive" in n or n == "hub" or n.startswith("hub.")
             or (n.startswith("lionagi.") and not n.startswith(("lionagi.runtime", "lionagi.handlers")))))
"""


def _probe(source: str) -> list[str]:
    env = {**os.environ, "PYTHONPATH": str(REPO)}
    done = subprocess.run(
        [sys.executable, "-c", source], capture_output=True, text=True, cwd=REPO, env=env
    )
    assert done.returncode == 0, done.stderr
    return done.stdout.splitlines()


def test_importing_lionagi_or_the_runtime_loads_no_handler():
    before, after = _probe(_LOADED)
    assert before == "[]"
    assert after == "True"  # the same reading sees the handlers once they are imported


def test_the_handlers_import_whole_and_load_nothing_outside_them_and_the_runtime():
    names, loaded = _probe(_WHOLE)
    assert "'lionagi.handlers.function'" in names
    assert loaded == "[]"


def _beyond(named: list[str]) -> list[str]:
    """The named modules a handler may not import: lionagi beyond the runtime and the handlers, the
    hub, or khive."""
    return [
        n
        for n in named
        if "khive" in n
        or _under(n, "hub")
        or (_under(n, "lionagi") and not _under(n, "lionagi.runtime", "lionagi.handlers"))
    ]


def test_no_import_statement_of_a_handler_reaches_outside_however_deep():
    planted = (
        "def later():\n"
        "    if True:\n"
        "        from lionagi.backends import Anthropic\n"
        "        from .. import tools\n"
        "        from .function import function_handler\n"
        "        from lionagi.runtime.actor import Handler\n"
        "        import khive\n"
    )
    # the reading finds each at any depth, and an import of the runtime or a handler is none of them
    assert sorted(_beyond(_named(planted, "lionagi.handlers"))) == [
        "khive",
        "lionagi.backends",
        "lionagi.tools",
    ]
    found = {name: _beyond(named) for name, named in _tree(HANDLERS, "lionagi.handlers").items()}
    assert "function.py" in found
    assert found == {name: [] for name in found}


def test_neither_the_runtime_nor_a_backend_imports_the_handlers():
    planted = "def later():\n    from lionagi.handlers.function import function_handler\n    from ..handlers import x\n"
    assert [n for n in _named(planted, "lionagi.backends") if _under(n, "lionagi.handlers")] == [
        "lionagi.handlers.function",
        "lionagi.handlers",
    ]
    for package in ("runtime", "backends"):
        found = {
            name: [n for n in named if _under(n, "lionagi.handlers")]
            for name, named in _tree(REPO / "lionagi" / package, f"lionagi.{package}").items()
        }
        assert len(found) > 3
        assert found == {name: [] for name in found}
