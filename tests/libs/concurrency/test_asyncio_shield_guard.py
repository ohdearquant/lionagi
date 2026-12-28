"""No code under lionagi/ outside the runtime calls ``asyncio.shield``.

On CPython 3.14.7 and 3.14.8, ``asyncio.shield`` reports the inner future's failure to the
event loop's exception handler when the awaiting caller was cancelled first, and the default
handler logs the exception text.
"""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
SOURCE_TREES = ("lionagi",)
# tests/runtime holds the runtime to its own rules.
STANDALONE = "lionagi/runtime/"


def _asyncio_shield_lines(tree: ast.AST) -> list[int]:
    """Line numbers where a module reaches ``asyncio.shield``, however it spells the access.

    Covers ``asyncio.shield``, ``asyncio.tasks.shield``, ``import asyncio as alias`` followed by
    ``alias.shield`` and ``from asyncio import shield [as alias]``. A ``shield`` that does not come
    from asyncio (a function of that name, a ``shield=True`` keyword) is not
    reported.
    """
    asyncio_names: set[str] = set()
    tasks_names: set[str] = set()
    shield_names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "asyncio" or (alias.name == "asyncio.tasks" and not alias.asname):
                    asyncio_names.add(alias.asname or "asyncio")
                elif alias.name == "asyncio.tasks":
                    tasks_names.add(alias.asname)
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            for alias in node.names:
                if node.module == "asyncio" and alias.name == "tasks":
                    tasks_names.add(alias.asname or "tasks")
                elif node.module in {"asyncio", "asyncio.tasks"} and alias.name == "shield":
                    shield_names.add(alias.asname or "shield")

    lines = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr == "shield":
            owner = node.value
            if isinstance(owner, ast.Name) and owner.id in asyncio_names | tasks_names:
                lines.append(node.lineno)
            elif (
                isinstance(owner, ast.Attribute)
                and owner.attr == "tasks"
                and isinstance(owner.value, ast.Name)
                and owner.value.id in asyncio_names
            ):
                lines.append(node.lineno)
        elif isinstance(node, ast.Name) and node.id in shield_names:
            lines.append(node.lineno)
    return sorted(lines)


def _source_files() -> list[Path]:
    return sorted(
        path
        for tree in SOURCE_TREES
        for path in (ROOT / tree).rglob("*.py")
        if not path.relative_to(ROOT).as_posix().startswith(STANDALONE)
    )


def test_the_scan_leaves_out_the_runtime_alone():
    scanned = [path.relative_to(ROOT).as_posix() for path in _source_files()]
    assert any(path.startswith("lionagi/") for path in scanned)
    assert not any(path.startswith(STANDALONE) for path in scanned)
    assert any((ROOT / STANDALONE).rglob("*.py"))


def test_detector_reports_every_spelling_of_asyncio_shield():
    spellings = [
        "import asyncio\nasyncio.shield(work())\n",
        "import asyncio as _asyncio\n_asyncio.shield(work())\n",
        "import asyncio.tasks\nasyncio.tasks.shield(work())\n",
        "import asyncio.tasks as tasks\ntasks.shield(work())\n",
        "from asyncio import tasks\ntasks.shield(work())\n",
        "from asyncio import shield\nshield(work())\n",
        "from asyncio import shield as guarded\nguarded(work())\n",
        "from asyncio.tasks import shield\nshield(work())\n",
        "import asyncio\n\n\nasync def f():\n    return await asyncio.wait_for(asyncio.shield(w()), 1)\n",
        "import asyncio\n\n\ndef f():\n    import asyncio as inner\n    return inner.shield\n",
    ]
    for source in spellings:
        assert _asyncio_shield_lines(ast.parse(source)), source


def test_detector_ignores_shields_that_are_not_asyncios():
    sources = [
        "from elsewhere import shield\nshield(work)\n",
        "import elsewhere\nwith elsewhere.CancelScope(shield=True):\n    pass\n",
        "import asyncio\nasyncio.wait_for(work(), 1)\n",
        "class Wrapper:\n    def shield(self):\n        pass\n\n\nWrapper().shield()\n",
    ]
    for source in sources:
        assert _asyncio_shield_lines(ast.parse(source)) == [], source


def test_no_asyncio_shield():
    offenders = [
        f"{path.relative_to(ROOT).as_posix()}:{line}"
        for path in _source_files()
        for line in _asyncio_shield_lines(ast.parse(path.read_text(encoding="utf-8")))
    ]
    assert offenders == [], f"asyncio.shield logs what it shields: {offenders}"
