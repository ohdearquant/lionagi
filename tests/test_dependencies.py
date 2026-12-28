"""What `pyproject.toml` asks for is what the package and its tests import."""

import ast
import re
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
BROUGHT_BY_THE_USER = {
    "ipython",
    "matplotlib",
    "msgspec",
    "numpy",
    "pytest",
    "rapidfuzz",
}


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
REQUIRED = _names(PROJECT["dependencies"])
EXTRAS = {
    name: _names(rows) for name, rows in PROJECT["optional-dependencies"].items() if name != "all"
}


def test_the_package_requires_what_it_imports_and_nothing_else():
    assert len(IMPORTED) > len(REQUIRED)
    assert {name for name, needed in IMPORTED.items() if needed} - {
        "httpx",
        "pandas",
        "pytest",
    } <= REQUIRED
    assert not REQUIRED - set(IMPORTED)


def test_an_extra_names_a_package_that_is_imported():
    assert EXTRAS
    for name, rows in EXTRAS.items():
        assert rows <= set(IMPORTED) - REQUIRED, name
    whole = {f"lionagi[{name}]" for name in EXTRAS}
    assert set(PROJECT["optional-dependencies"]["all"]) == whole


def test_every_other_import_is_known():
    assert set(IMPORTED) - REQUIRED - set().union(*EXTRAS.values()) == BROUGHT_BY_THE_USER


@pytest.mark.parametrize("folder", ["tests", "scripts", "benchmarks"])
def test_what_the_tests_and_scripts_import_is_declared(folder):
    """A package that only another one brings leaves with it, and a full environment does not show that."""
    folders = ("tests", "scripts", "benchmarks")
    own = {path.stem for name in folders for path in (ROOT / name).rglob("*.py")}
    own |= {"lionagi", *folders}
    declared = REQUIRED.union(*EXTRAS.values(), _names(PYPROJECT["dependency-groups"]["dev"]))
    needed = {name for name, always in _imported(folder, own).items() if always}
    assert not needed - declared
