from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]


def _schema_files() -> list[Path]:
    return sorted(
        path
        for root in (
            REPO_ROOT / "lionhub" / "src" / "lionhub" / "providers",
            REPO_ROOT / "lionagi" / "service" / "connections",
        )
        for path in root.rglob("*.py")
        if path.name == "_schemas.py" or path.name.endswith("_schemas.py")
    )


def _module_name(path: Path) -> str:
    source_root = (
        REPO_ROOT / "lionhub" / "src" if path.is_relative_to(REPO_ROOT / "lionhub") else REPO_ROOT
    )
    return ".".join(path.relative_to(source_root).with_suffix("").parts)


def _is_register_decorator(node: ast.expr) -> bool:
    target = node.func if isinstance(node, ast.Call) else node
    return isinstance(target, ast.Attribute) and target.attr == "register"


def _run_fresh(script: str) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join(
        filter(None, (str(REPO_ROOT), str(REPO_ROOT / "lionhub" / "src"), env.get("PYTHONPATH")))
    )
    return subprocess.run(
        [sys.executable, "-c", script],
        check=True,
        capture_output=True,
        text=True,
        env=env,
    )


def test_schema_only_modules_have_no_registration_decorators() -> None:
    files = _schema_files()
    observed = {path.relative_to(REPO_ROOT).as_posix() for path in files}
    expected = {
        "lionhub/src/lionhub/providers/_chat_schemas.py",
        "lionhub/src/lionhub/providers/openai/_audio_schemas.py",
        "lionhub/src/lionhub/providers/exa/_schemas.py",
        "lionhub/src/lionhub/providers/firecrawl/_schemas.py",
    }
    assert expected <= observed

    violations: list[tuple[str, int]] = []
    for path in files:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            for decorator in getattr(node, "decorator_list", ()):
                if _is_register_decorator(decorator):
                    violations.append((path.relative_to(REPO_ROOT).as_posix(), node.lineno))
    assert violations == []


def test_importing_schema_only_modules_does_not_register_endpoints() -> None:
    modules = [_module_name(path) for path in _schema_files()]
    script = f"""
import importlib
from lionagi.service.connections.registry import EndpointRegistry

assert EndpointRegistry._loaded is False
assert EndpointRegistry._entries == []
for module in {json.dumps(modules)}:
    before = tuple(EndpointRegistry._entries)
    importlib.import_module(module)
    assert tuple(EndpointRegistry._entries) == before, module
assert EndpointRegistry._loaded is False
"""
    _run_fresh(script)


def test_resolving_ollama_chat_schema_does_not_register_endpoint() -> None:
    script = """
from lionagi.service.connections.registry import EndpointRegistry
assert EndpointRegistry._loaded is False
assert EndpointRegistry._entries == []

from lionhub.providers.ollama._config import OllamaConfigs
resolved = OllamaConfigs.CHAT.options

assert resolved.__name__ == "OpenAIChatCompletionsRequest"
assert EndpointRegistry._loaded is False
assert EndpointRegistry._entries == []
"""
    _run_fresh(script)


def test_importing_schema_only_modules_leaves_the_warning_filters_alone() -> None:
    # A filter installed at import time would silence warnings for every module the
    # process loads afterwards, not only the one that installed it.
    modules = [_module_name(path) for path in _schema_files()]
    script = f"""
import importlib
import warnings

before = list(warnings.filters)
for module in {json.dumps(modules)}:
    importlib.import_module(module)
    added = [entry for entry in warnings.filters if entry not in before]
    assert added == [], (module, added)
"""
    _run_fresh(script)


def test_importing_schema_only_modules_emits_no_warning() -> None:
    modules = [_module_name(path) for path in _schema_files()]
    script = f"""
import importlib
import warnings

with warnings.catch_warnings(record=True) as caught:
    warnings.simplefilter("always")
    for module in {json.dumps(modules)}:
        importlib.import_module(module)
assert caught == [], [(w.category.__name__, w.filename, w.lineno, str(w.message)) for w in caught]
"""
    _run_fresh(script)
