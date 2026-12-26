# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""The shared chat request schema lives in ``lionhub.providers._chat_schemas``.

Its two old paths, ``lionagi.service.connections._chat_schemas`` and
``lionagi.providers.openai._chat_schemas``, resolve to it through the moved-module table, whose
own tests check the identity and the one warning per old path. These check that no repository
caller is left on an old path.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import warnings
from pathlib import Path

from lionagi.libs.schema.load_pydantic_model_from_schema import load_pydantic_model_from_schema

REPO_ROOT = Path(__file__).resolve().parents[4]
HUB_SRC = REPO_ROOT / "lionhub" / "src"
NEW = "lionhub.providers._chat_schemas"
OLD_PATHS = (
    "lionagi.service.connections._chat_schemas",
    "lionagi.providers.openai._chat_schemas",
)
CHAT_MODULES = (
    "lionhub.providers.deepseek.chat",
    "lionhub.providers.google.chat",
    "lionhub.providers.lattice.chat",
    "lionhub.providers.ollama.chat",
    "lionhub.providers.openai.chat",
    "lionhub.providers.openrouter.chat",
)
CONFIG_MODULES = (
    "lionhub.providers.google._config",
    "lionhub.providers.groq._config",
    "lionhub.providers.nvidia_nim._config",
    "lionhub.providers.ollama._config",
    "lionhub.providers.openai._config",
)
# Callers that name the module without importing it at load time.
OTHER_CALLERS = ("lionhub.agent.factory", "lionhub.serve.mcp.dispatch")


def _module_name(path: Path) -> str:
    return ".".join(path.relative_to(HUB_SRC).with_suffix("").parts)


def test_the_callers_in_the_hub_are_the_ones_these_tests_cover():
    schema_file = HUB_SRC / "lionhub" / "providers" / "_chat_schemas.py"
    assert schema_file.is_file()
    callers = {
        _module_name(path)
        for path in (HUB_SRC / "lionhub").rglob("*.py")
        if path != schema_file and "_chat_schemas" in path.read_text(encoding="utf-8")
    }
    assert callers == set(CHAT_MODULES + CONFIG_MODULES + OTHER_CALLERS)


def test_no_caller_in_the_repository_names_an_old_path():
    moved_table = REPO_ROOT / "lionagi" / "_moved.py"
    roots = (REPO_ROOT / "lionagi", HUB_SRC, REPO_ROOT / "apps")
    named = {
        path.relative_to(REPO_ROOT).as_posix()
        for root in roots
        for path in root.rglob("*.py")
        if any(old in path.read_text(encoding="utf-8") for old in OLD_PATHS)
    }
    # The move table names both old paths, so the scan reads the files it walks.
    assert named == {moved_table.relative_to(REPO_ROOT).as_posix()}


def test_every_caller_reaches_the_schema_without_a_deprecation_warning():
    script = f"""
import importlib, sys, warnings
from enum import Enum

with warnings.catch_warnings():
    warnings.simplefilter("ignore")  # lionagi 2.0.0 drops both names, and this program reads them
    from lionagi.service.connections.provider_config import LazyType, ProviderConfig
warnings.simplefilter("error", DeprecationWarning)

for name in {json.dumps(CHAT_MODULES + CONFIG_MODULES)}:
    importlib.import_module(name)
resolved = set()
for name in {json.dumps(CONFIG_MODULES)}:
    for value in list(vars(sys.modules[name]).values()):
        if isinstance(value, type) and issubclass(value, ProviderConfig) and issubclass(value, Enum):
            for member in value:
                raw = member.value[3] if len(member.value) > 3 else None
                if isinstance(raw, LazyType) and "_chat_schemas" in repr(raw):
                    resolved.add((name, member.options.__module__))
assert {{name for name, _ in resolved}} == set({json.dumps(CONFIG_MODULES)}), resolved
assert {{module for _, module in resolved}} == {{{NEW!r}}}, resolved
assert {NEW!r} in sys.modules
for old in {json.dumps(OLD_PATHS)}:
    assert old not in sys.modules, old
print("ok")
"""
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join(
        filter(None, (str(REPO_ROOT), str(HUB_SRC), env.get("PYTHONPATH")))
    )
    proc = subprocess.run(  # noqa: S603 -- this interpreter, a fixed program
        [sys.executable, "-c", script],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
    )
    assert proc.returncode == 0, proc.stdout[-2000:] + proc.stderr[-2000:]
    assert proc.stdout.strip().endswith("ok")


def test_the_chat_json_schema_format_rebuilds_from_its_own_schema():
    from lionhub.providers._chat_schemas import JSONSchemaFormat

    with warnings.catch_warnings():
        warnings.simplefilter("error")
        cls = load_pydantic_model_from_schema(
            JSONSchemaFormat.model_json_schema(), "JSONSchemaFormat"
        )
    payload = {"name": "out", "schema": {"type": "object"}, "strict": True}

    assert cls.model_validate(payload).model_dump(by_alias=True) == payload
