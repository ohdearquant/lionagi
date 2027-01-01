"""Which part of lionagi may import which (ADR-0122 Amendment 1), and what an import loads.

A part is a module or a folder directly under `lionagi`. What a part imports from outside lionagi is in
`test_dependencies.py`.
"""

import ast
import graphlib
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

import lionagi

ROOT = Path(lionagi.__file__).parent

# A part that imports one that is not in its row, or no longer imports one that is, fails the test below.
MAY_IMPORT = {
    "version": "",
    "_errors": "",
    "_deprecation": "",
    "migration": "",
    "ln": "",
    "runtime": "",
    "backends": "runtime",
    "handlers": "runtime",
    "_class_registry": "ln",
    "libs": "handlers ln",
    "_paths": "_errors",
    "config": "_paths",
    "settings": "_errors _paths",
    "plugins": "_paths libs ln migration settings version",
    "protocols": "_class_registry libs ln",
    "conversation": "_deprecation _errors backends config handlers libs ln plugins protocols runtime",
    "operations": "_errors conversation libs ln protocols runtime settings",
    "testing": "backends conversation runtime",
    "__init__": "conversation ln operations protocols version",
}
# These go against that order. They stand inside a function, or where only a type checker reads them.
LATER = {
    ("conversation", "operations"),
    ("conversation", "testing"),
    ("protocols", "conversation"),
}


def _imported(source, package):
    """Each part of lionagi that *source*, a module of *package*, names in an import, and whether the import
    runs when the module is loaded."""

    def read(node, loads):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda):
            loads = False
        elif isinstance(node, ast.If) and "TYPE_CHECKING" in ast.unparse(node.test):
            loads = False
        names = []
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            above = package.split(".")[: 1 - node.level or None] if node.level else []
            module = ".".join([*above, *filter(None, [node.module])])
            names = [f"{module}.{alias.name}" for alias in node.names]
        elif isinstance(node, ast.Call) and ast.unparse(node.func).endswith(
            ("import_module", "__import__")
        ):
            given = [*node.args, *(k.value for k in node.keywords)]
            names = [a.value for a in given if isinstance(getattr(a, "value", None), str)]
            above = next((name for name in names if not name.startswith(".")), package)
            names = [
                importlib.util.resolve_name(n, above) if n.startswith(".") else n for n in names
            ]
        for name in names:
            top, _, rest = name.partition(".")
            if top == "lionagi":
                yield rest.partition(".")[0] or "__init__", loads
        for child in ast.iter_child_nodes(node):
            yield from read(child, loads)

    return set(read(ast.parse(source), True))


def test_each_way_to_import_is_seen():
    source = """
import lionagi.ln.types
from lionagi import plugins
from . import model
from ..runtime.actor import Actor
from ..runtime import (actor)
if TYPE_CHECKING:
    from ..operations.run import run
class A:
    def f(self):
        with x:
            from .. import settings
        importlib.import_module("lionagi.testing")
        import_module(name="lionagi.libs")
        __import__("lionagi.config")
        import_module("..backends", "lionagi.runtime")
        import_module(package=__package__, name="..handlers")
import json, lionagi
"""
    assert _imported(source, "lionagi.conversation") == {
        ("ln", True),
        ("plugins", True),
        ("conversation", True),
        ("runtime", True),
        ("operations", False),
        ("settings", False),
        ("testing", False),
        ("libs", False),
        ("config", False),
        ("runtime", False),  # the package that the name after it starts from
        ("backends", False),
        ("handlers", False),
        ("__init__", True),
    }
    assert _imported("from ...ln import x", "lionagi.runtime.flow") == {("ln", True)}


def test_each_part_imports_what_its_row_names_and_nothing_else():
    found, loaded = {}, set()
    for path in ROOT.rglob("*.py"):
        inner = path.relative_to(ROOT).with_suffix("").parts
        part = inner[0]
        row = found.setdefault(part, set())
        for other, loads in _imported(path.read_text(), ".".join(("lionagi", *inner[:-1]))):
            if other != part:
                row.add(other)
                loaded |= {(part, other)} if loads else set()
    allowed = {part: set(row.split()) for part, row in MAY_IMPORT.items()}
    for part, other in LATER:
        allowed[part].add(other)
    assert found == allowed
    assert not loaded & LATER


def test_the_rows_have_an_order():
    """No part is under another that is under it."""
    rows = {part: row.split() for part, row in MAY_IMPORT.items()}
    order = list(graphlib.TopologicalSorter(rows).static_order())
    assert set(order) == set(rows)
    for part, other in LATER:
        assert order.index(part) < order.index(other)


PROGRAM = """
import importlib, json, pkgutil, sys, time


def parts():
    return sorted({n.split(".")[1] for n in sys.modules if n.startswith("lionagi.")})


before = set(sys.modules)
began = time.perf_counter()
import lionagi

took = time.perf_counter() - began
others = {n.split(".")[0] for n in set(sys.modules) - before} - set(sys.stdlib_module_names)
seen = {"lionagi": parts()}
for name in ("runtime", "backends", "handlers", "protocols", "conversation"):
    part = importlib.import_module(f"lionagi.{name}")
    for module in pkgutil.walk_packages(part.__path__, f"lionagi.{name}."):
        importlib.import_module(module.name)
    seen[name] = parts()
print(json.dumps({"took": took, "others": sorted(others), "seen": seen}))
"""


@pytest.fixture(scope="module")
def fresh():
    """What a new process has loaded after `import lionagi`, and then after each of five parts as a whole."""
    done = subprocess.run(
        [sys.executable, "-c", PROGRAM], capture_output=True, text=True, timeout=60
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout.splitlines()[-1])


def test_importing_lionagi_loads_next_to_nothing(fresh):
    assert fresh["seen"]["lionagi"] == ["ln", "version"]
    assert fresh["others"] == ["lionagi", "typing_extensions"]


def test_the_runtime_the_backends_and_the_handlers_load_nothing_else_of_lionagi(fresh):
    seen = fresh["seen"]
    assert seen["runtime"] == ["ln", "runtime", "version"]
    assert seen["backends"] == ["backends", *seen["runtime"]]
    assert seen["handlers"] == ["backends", "handlers", *seen["runtime"]]


def test_what_goes_against_the_order_is_not_loaded(fresh):
    """However the import is written: the table above reads the code, and this runs it."""
    for part, other in LATER:
        assert part in fresh["seen"][part]
        assert other not in fresh["seen"][part]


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
