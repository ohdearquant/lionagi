"""What `pyproject.toml` asks for is what the package and its tests import."""

import ast
import os
import re
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PYPROJECT = tomllib.loads((ROOT / "pyproject.toml").read_text())
PROJECT = PYPROJECT["project"]
# the distribution of a module, where its name is another one
DISTRIBUTION = {"yaml": "pyyaml", "pydantic_core": "pydantic", "_pytest": "pytest"}
# imported only where the program calls for one, and named by no extra: the user installs it
BROUGHT_BY_THE_USER = {"ipython", "pytest"}


def _names(requirements):
    return {re.match(r"[A-Za-z0-9_.-]+", r)[0].lower().replace("_", "-") for r in requirements}


def _imported(folder, own):
    """Every distribution the modules of *folder* import: whether some module needs it to be imported at all.
    *own* names the modules that are the project's."""
    found = {}
    for path in sorted((ROOT / folder).rglob("*.py")):
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                modules = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and not node.level:
                modules = [node.module]
            else:
                continue
            for module in (name.split(".")[0] for name in modules):
                if module in sys.stdlib_module_names or module in own:
                    continue
                name = DISTRIBUTION.get(module, module.lower().replace("_", "-"))
                found[name] = found.get(name, False) or node in tree.body
    return found


IMPORTED = _imported("lionagi", {"lionagi"})
APPS = {
    path.parent.name: tomllib.loads(path.read_text())
    for path in sorted((ROOT / "apps").glob("*/pyproject.toml"))
}
REQUIRED = _names(PROJECT["dependencies"])
EXTRAS = {
    name: _names(rows) for name, rows in PROJECT["optional-dependencies"].items() if name != "all"
}


def test_the_package_requires_what_it_imports_and_nothing_else():
    assert len(IMPORTED) > len(REQUIRED)
    assert {name for name, needed in IMPORTED.items() if needed} - {
        "pandas",
        "pytest",
    } <= REQUIRED
    assert not REQUIRED - set(IMPORTED)


def test_an_extra_names_a_package_that_is_imported_or_one_of_apps():
    assert EXTRAS
    for name, rows in EXTRAS.items():
        ours = {APPS[name]["project"]["name"]} if name in APPS else set(IMPORTED) - REQUIRED
        assert rows <= ours, name
    whole = {f"lionagi[{name}]" for name in EXTRAS}
    assert set(PROJECT["optional-dependencies"]["all"]) == whole


def test_the_apps_are_released_with_the_library():
    """Each has the version of the library, asks for that one, and is an extra that asks for it in turn."""
    assert set(APPS) == {"cli", "mcp"}
    version = PROJECT["version"]
    for name, app in APPS.items():
        row = app["project"]
        assert (row["version"], row["dependencies"]) == (version, [f"lionagi=={version}"])
        assert PROJECT["optional-dependencies"][name] == [f"{row['name']}=={version}"]
        assert row["requires-python"] == PROJECT["requires-python"]
        assert set(_imported(f"apps/{name}", {"lionagi", row["name"].replace("-", "_")})) == set()


def test_every_other_import_is_known():
    assert set(IMPORTED) - REQUIRED - set().union(*EXTRAS.values()) == BROUGHT_BY_THE_USER


@pytest.mark.parametrize("folder", ["tests", "scripts", "benchmarks"])
def test_what_the_tests_and_scripts_import_is_declared(folder):
    """A package that only another one brings leaves with it, and a full environment does not show that."""
    folders = ("tests", "scripts", "benchmarks")
    own = {path.stem for name in folders for path in (ROOT / name).rglob("*.py")}
    own |= {
        "lionagi",
        *folders,
        *(app["project"]["name"].replace("-", "_") for app in APPS.values()),
    }
    declared = REQUIRED.union(*EXTRAS.values(), _names(PYPROJECT["dependency-groups"]["dev"]))
    needed = {name for name, always in _imported(folder, own).items() if always}
    assert not needed - declared


# what 1.x installed and 2.0 does not, by the name it is imported by
LEFT = "anyio dotenv orjson packaging pydantic_settings sniffio yaml".split()
PROGRAM = """
import asyncio, sys

LEFT = set(sys.argv[1:])

class Absent:
    def find_spec(self, name, path=None, target=None):
        if name.split(".")[0] in LEFT:
            raise ModuleNotFoundError(name, name=name)

sys.meta_path.insert(0, Absent())
from lionagi import Builder, Session
from lionagi.testing import TestBranch

asked = []

def add(a: int, b: int) -> int:
    'Adds two numbers.'
    asked.append((a, b))
    return a + b

def text(content):
    return {"type": "text", "content": content}

async def main():
    assert await TestBranch.from_responses([text("hello")]).chat("hi") == "hello"
    call = {"type": "tool_call", "name": "add", "arguments": {"a": 2, "b": 3}}
    branch = TestBranch.from_responses([call, text("5")])
    branch.register_tools(add)
    said = [message async for message in branch.run("2 + 3?", tools=True)]
    assert said[-1].response == "5" and asked == [(2, 3)]
    branch = TestBranch.from_responses([text("one"), text("two")])
    session, graph = Session(), Builder("g")
    session.include_branches(branch)
    first = graph.add_operation("communicate", instruction="a", branch=branch)
    graph.add_operation("communicate", instruction="b", depends_on=[first], branch=branch)
    done = await session.flow(graph.get_graph())
    assert list(done["operation_results"].values()) == ["one", "two"]

asyncio.run(main())
print("ran without", *sorted(LEFT))
"""


def test_a_chat_a_tool_call_and_a_flow_need_no_package_that_left():
    done = subprocess.run(
        [sys.executable, "-c", PROGRAM, *LEFT],
        capture_output=True,
        text=True,
        check=False,
        cwd=ROOT,
        env=dict(os.environ),
        timeout=60,
    )
    assert done.stdout.split() == ["ran", "without", *LEFT], done.stderr
