"""The new Branch does not need what leaves with lionagi 1.x: its model layer, its own chat and stream
runs, its Branch and its Session (ADR-0158 D1, ADR-0159 D1)."""

import ast
import pathlib
import subprocess
import sys

import pytest

import lionagi.conversation as package

__all__ = ()

SOURCES = sorted(pathlib.Path(package.__file__).parent.glob("*.py"))
# never, not even where a method asks for it
LEAVE = (
    "lionagi.service",
    "lionagi._runs",
    "lionagi.operations.chat",
    "lionagi.session",
)
# and these only inside a function, so that loading a Branch loads none of them
LATER = ("lionagi.operations",)


def imported(tree: ast.AST, package: str = "lionagi.conversation", inside: bool = False):
    """Each module an import names, and whether a function holds it. What only a type checker reads is
    left out."""
    for node in ast.iter_child_nodes(tree):
        if isinstance(node, ast.If) and "TYPE_CHECKING" in ast.dump(node.test):
            continue
        if isinstance(node, ast.Import):
            yield from ((alias.name, inside) for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            module = f"{package}.{node.module or ''}" if node.level else node.module
            yield from ((f"{module}.{alias.name}", inside) for alias in node.names)
        else:
            held = inside or isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda)
            yield from imported(node, package, held)


def within(module: str, names: tuple[str, ...]) -> bool:
    return any(module == n or module.startswith(n + ".") for n in names)


def refused(source: str) -> list[str]:
    return [
        module
        for module, inside in imported(ast.parse(source))
        if within(module, LEAVE) or (within(module, LATER) and not inside)
    ]


@pytest.mark.parametrize("path", SOURCES, ids=lambda p: p.name)
def test_nothing_that_leaves_with_1x_is_imported(path):
    assert refused(path.read_text()) == []


def test_the_messages_import_no_operation():
    """ADR-0163 Amendment 3: the operations stand on the protocols, and not the other way round."""
    folder = pathlib.Path(package.__file__).parents[1] / "protocols"
    sources = sorted(folder.rglob("*.py"))
    assert "instruction.py" in {path.name for path in sources}
    for path in sources:
        named = [module for module, _ in imported(ast.parse(path.read_text()), "lionagi.protocols")]
        assert not [module for module in named if within(module, LATER)], path


def test_the_reading_above_finds_each_kind_of_import():
    assert {"branch.py", "model.py", "_chat.py"} <= {p.name for p in SOURCES}
    source = """
import lionagi.service
from lionagi import _runs
from lionagi.operations.fields import Instruct
if TYPE_CHECKING:
    from lionagi.service import iModel
class A:
    def f(self):
        from lionagi.operations.fields import Instruct
        from lionagi.operations.chat.chat import chat
        with x:
            from lionagi.session import branch
"""
    assert refused(source) == [
        "lionagi.service",
        "lionagi._runs",
        "lionagi.operations.fields.Instruct",
        "lionagi.operations.chat.chat.chat",
        "lionagi.session.branch",
    ]


def test_the_package_names_what_it_gives_and_loads_it_when_asked():
    script = """
import sys
import lionagi.conversation as c
assert not {"lionagi.conversation.branch", "lionagi.runtime"} & {*sys.modules}
assert c.Branch.__module__ == "lionagi.conversation.branch"
assert c.Session.__module__ == "lionagi.conversation.session"
assert "lionagi.runtime" not in sys.modules and "lionagi.backends" not in sys.modules
assert c.iModel.__module__ == "lionagi.conversation.model"
"""
    ran = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True)
    assert ran.returncode == 0, ran.stderr
    names = (
        "Branch",
        "LoopBreak",
        "LoopControl",
        "LoopDirective",
        "MCPTools",
        "Session",
        "ToolCall",
    )
    names += ("Turn", "iModel", "load_mcp_tools")
    assert package.__all__ == names
    with pytest.raises(AttributeError, match="no attribute 'Actor'"):
        package.Actor
