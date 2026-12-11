"""lionhub reads lionagi's settings through the public ``lionagi.settings`` module."""

from __future__ import annotations

import ast
from pathlib import Path

import lionagi.settings

_SRC = Path(__file__).resolve().parents[2] / "src" / "lionhub"
_MODULES = ("lionagi._settings", "lionagi.settings")


def _settings_imports() -> list[tuple[str, str, tuple[str, ...]]]:
    """Every import of lionagi's settings modules in lionhub's sources."""
    found: list[tuple[str, str, tuple[str, ...]]] = []
    for path in sorted(_SRC.rglob("*.py")):
        rel = str(path.relative_to(_SRC))
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module in _MODULES:
                found.append((rel, node.module, tuple(alias.name for alias in node.names)))
            elif isinstance(node, ast.ImportFrom) and node.module == "lionagi":
                names = tuple(alias.name for alias in node.names)
                if "_settings" in names or "settings" in names:
                    found.append((rel, "lionagi", names))
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name in _MODULES:
                        found.append((rel, alias.name, ()))
    return found


def test_lionhub_imports_no_private_settings_module():
    found = _settings_imports()
    # The population judged below: an empty walk would pass the absence check.
    assert any(module == "lionagi.settings" for _rel, module, _names in found)
    private = [
        (rel, module)
        for rel, module, names in found
        if module == "lionagi._settings" or (module == "lionagi" and "_settings" in names)
    ]
    assert private == []


def test_every_settings_name_lionhub_imports_is_public():
    public = set(lionagi.settings.__all__)
    outside = [
        (rel, name)
        for rel, module, names in _settings_imports()
        if module == "lionagi.settings"
        for name in names
        if name not in public
    ]
    assert outside == []


def test_each_public_name_is_the_implementation():
    from lionagi import _settings

    for name in lionagi.settings.__all__:
        assert getattr(lionagi.settings, name) is getattr(_settings, name)
