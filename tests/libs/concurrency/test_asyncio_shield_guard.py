"""No code under lionagi/ outside the runtime calls ``asyncio.shield``.

On CPython 3.14.7 and 3.14.8 it reports the inner future's failure to the event loop's exception handler when the
caller was cancelled first, and the default handler logs the exception's text. tests/runtime holds the runtime to its
own rules.
"""

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3] / "lionagi"


def _shields(source: str) -> list[int]:
    """The lines that take a name `shield` from anything: no module here has one of its own."""
    return [
        node.lineno
        for node in ast.walk(ast.parse(source))
        if (isinstance(node, ast.Attribute) and node.attr == "shield")
        or (isinstance(node, ast.ImportFrom) and any(one.name == "shield" for one in node.names))
    ]


def test_no_asyncio_shield():
    assert _shields("import asyncio as a\na.tasks.shield(work())\n") == [2]
    assert _shields("from asyncio import shield as guarded\n") == [1]
    sources = {
        path.relative_to(ROOT).as_posix(): path.read_text(encoding="utf-8")
        for path in ROOT.rglob("*.py")
    }
    found = {name for name, source in sources.items() if _shields(source)}
    assert found == {"runtime/flow/driver.py"}
