"""No part of lionagi imports another in a circle or upward, and what `import lionagi` loads.

A part is a module or a folder directly under `lionagi`. What a part imports from outside lionagi is in
`test_dependencies.py`.
"""

import ast
import graphlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

import lionagi

ROOT = Path(lionagi.__file__).parent


def _loaded(source, package):
    """Each part of lionagi that *source*, a module of *package*, imports when it is loaded."""

    def read(node):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda):
            return
        if isinstance(node, ast.If) and "TYPE_CHECKING" in ast.unparse(node.test):
            return
        names = []
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            above = package.split(".")[: 1 - node.level or None] if node.level else []
            module = ".".join([*above, *filter(None, [node.module])])
            names = [f"{module}.{alias.name}" for alias in node.names]
        for name in names:
            top, _, rest = name.partition(".")
            if top == "lionagi":
                yield rest.partition(".")[0] or "__init__"
        for child in ast.iter_child_nodes(node):
            yield from read(child)

    return set(read(ast.parse(source)))


def test_each_way_to_import_is_seen():
    source = """
import lionagi.ln.types
from lionagi import plugins
from . import model
from ..runtime.actor import Actor
if TYPE_CHECKING:
    from ..operations.run import run
class A:
    from .. import settings
    def f(self):
        from .. import testing
try:
    import json, lionagi
except ImportError:
    from lionagi.libs import x
"""
    assert _loaded(source, "lionagi.conversation") == {
        *("ln", "plugins", "conversation", "runtime", "settings", "__init__", "libs")
    }
    assert _loaded("from ...ln import x", "lionagi.runtime.flow") == {"ln"}


def test_no_part_imports_in_a_circle_or_upward():
    parts = {}
    for path in ROOT.rglob("*.py"):
        inner = path.relative_to(ROOT).with_suffix("").parts
        loaded = _loaded(path.read_text(), ".".join(("lionagi", *inner[:-1])))
        parts.setdefault(inner[0], set()).update(loaded - {inner[0]})
    list(graphlib.TopologicalSorter(parts).static_order())  # a circle is an error that names it
    upper = {"conversation", "operations", "project"}
    assert {part for part, loaded in parts.items() if loaded & upper} <= {
        *upper,
        "testing",
        "__init__",
    }


PROGRAM = """
import json, sys, time

before = set(sys.modules)
began = time.perf_counter()
import lionagi

took = time.perf_counter() - began
others = {n.split(".")[0] for n in set(sys.modules) - before} - set(sys.stdlib_module_names)
parts = {n.split(".")[1] for n in sys.modules if n.startswith("lionagi.")}
print(json.dumps({"took": took, "others": sorted(others), "parts": sorted(parts)}))
"""


@pytest.fixture(scope="module")
def fresh():
    """What a new process has loaded after `import lionagi`."""
    done = subprocess.run(
        [sys.executable, "-c", PROGRAM], capture_output=True, text=True, timeout=60
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout.splitlines()[-1])


def test_importing_lionagi_loads_next_to_nothing(fresh):
    assert fresh["parts"] == ["ln", "version"]
    assert fresh["others"] == ["lionagi", "typing_extensions"]


WATCHED = """
import json, os, sys, threading

seen = []
home = os.path.realpath(os.environ["HOME"])
writes = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND


def audit(event, args):
    if event in ("open", "os.listdir", "os.scandir"):
        path = args[0] if args[0] is not None else "."
        path = "" if isinstance(path, int) else os.fsdecode(path)  # a number is a file opened before
        written = event == "open" and isinstance(args[2], int) and args[2] & writes
        if not written and not os.path.realpath(path).startswith(home):
            return
    elif not event.startswith(("os.", "shutil.", "socket.", "subprocess.", "sqlite3.")):
        return
    seen.append(event)


threading.Thread.start = lambda thread: seen.append("thread")
before = dict(os.environ), list(sys.path), os.getcwd()
sys.addaudithook(audit)
exec(sys.argv[1])
found = list(seen)
if before != (dict(os.environ), list(sys.path), os.getcwd()):
    found.append("changed")
print(json.dumps(found))
"""


@pytest.mark.parametrize(
    ("program", "found"),
    [
        ("import lionagi", []),
        ("import lionagi; [getattr(lionagi, name) for name in lionagi.__all__]", []),
        # and what it would see
        ("import socket; socket.socket()", ["socket.__new__"]),
        (
            "import subprocess; subprocess.Popen([sys.executable, '-V']).wait()",
            ["subprocess.Popen"],
        ),
        ("import sqlite3; sqlite3.connect(':memory:')", ["sqlite3.connect"]),
        ("import threading; threading.Thread(target=int).start()", ["thread"]),
        ("open(os.path.join(home, 'new'), 'w')", ["open"]),
        ("import pathlib; open(pathlib.Path(home, 'kept'))", ["open"]),
        ("open(os.fsencode(os.path.join(home, 'kept')))", ["open"]),
        ("os.listdir(home)", ["os.listdir"]),
        ("os.scandir(os.fsencode(home))", ["os.scandir"]),
        ("os.chdir(home); os.scandir()", ["os.scandir"]),
        ("import pathlib; os.listdir(pathlib.Path(home))", ["os.listdir"]),
        ("os.mkdir(os.path.join(home, 'new'))", ["os.mkdir"]),
        ("os.environ['NEW'] = '1'", ["changed"]),
    ],
)
def test_importing_lionagi_does_nothing_outside_its_process(tmp_path, program, found):
    """No connection, process, thread, database or written file, and nothing read in the home folder."""
    (tmp_path / "kept").touch()
    paths = [str(ROOT.parent), os.environ.get("PYTHONPATH", "")]
    done = subprocess.run(
        [sys.executable, "-B", "-P", "-c", WATCHED, program],
        capture_output=True,
        text=True,
        timeout=60,
        env={
            **os.environ,
            "HOME": str(tmp_path),
            "PYTHONPATH": os.pathsep.join(filter(None, paths)),
        },
    )
    assert done.returncode == 0, done.stderr
    seen = json.loads(done.stdout.splitlines()[-1])
    assert seen == [] if not found else found[0] in seen


@pytest.mark.performance
def test_importing_lionagi_is_fast(fresh):
    """It takes about 0.1 s, and the limit leaves room for a slow machine."""
    assert fresh["took"] < 5
