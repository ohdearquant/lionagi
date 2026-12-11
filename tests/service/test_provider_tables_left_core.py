# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""The CLI providers' tables and ``parse_model_spec`` stay out of the core.

They live in ``lionhub.providers.model_spec``. The core keeps the effort vocabulary and the
model-name suffix grammar in ``lionagi.service.providers``, which forwards the moved names to
the hub, and ``iModel`` reads a provider's effort field from its endpoint class. No core module
imports a moved name, by its old path or its new one, and the core module defines nothing else.
Every check reads source text, so none imports the hub.
"""

from __future__ import annotations

import ast
from functools import cache
from pathlib import Path

from tests._core_imports import ROOT, import_candidates, matching_imports, package_imports

PROVIDERS = ROOT / "lionagi" / "service" / "providers.py"
MODEL_SPEC = ROOT / "lionhub" / "src" / "lionhub" / "providers" / "model_spec.py"
KEPT = frozenset({"EFFORT_LEVELS", "normalize_effort", "_EFFORT_SUFFIX_RE", "split_effort_suffix"})
FORWARD = frozenset({"__all__", "_MODEL_SPEC_OLD_MODULE", "_MODEL_SPEC_NAMES", "__getattr__"})
# The hub module's model-data loaders came after the move, so no old import path ever named them.
HUB_ONLY = frozenset(
    {
        "_ANTHROPIC_PACKAGE",
        "_GOOGLE_PACKAGE",
        "_OPENAI_PACKAGE",
        "_PI_PACKAGE",
        "_CLAUDE_MODELS",
        "_CLAUDE_EFFORT_ALIASES",
        "_ANTHROPIC_NO_XHIGH_MODELS",
        "_anthropic_no_xhigh_models",
        "_clamp_claude_api_effort",
        "_CODEX_MODELS",
        "_CODEX_CEILING_LEVELS",
        "_codex_ceilings",
        "_GEMINI_EFFORT_TIERS",
        "_GEMINI_THREE_TIERS",
        "_gemini_effort_tiers",
        "_gemini_tier",
        "_backends",
    }
)


def _defined(path: Path) -> set[str]:
    names: set[str] = set()
    for node in ast.parse(path.read_text(encoding="utf-8")).body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                elts = target.elts if isinstance(target, ast.Tuple) else [target]
                names.update(t.id for t in elts if isinstance(t, ast.Name))
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names.add(node.target.id)
    return names


def _literal(path: Path, name: str):
    for node in ast.parse(path.read_text(encoding="utf-8")).body:
        if isinstance(node, ast.Assign) and any(
            getattr(t, "id", None) == name for t in node.targets
        ):
            value = node.value
            if isinstance(value, ast.Call):
                value = value.args[0]
            return ast.literal_eval(value)
    raise AssertionError(f"{path.name} assigns no {name}")


@cache
def _forwarded() -> tuple[str, ...]:
    return tuple(sorted(_literal(PROVIDERS, "_MODEL_SPEC_NAMES")))


def _moved_imports(path: Path, source: str | None = None) -> list[str]:
    # One parse per file, then one pass over its imports per target.
    candidates = import_candidates(path, source)
    hits = []
    for name in _forwarded():
        hits += matching_imports(path, candidates, f"service.providers.{name}")
    hits += matching_imports(path, candidates, "service._model_spec")
    hits += matching_imports(path, candidates, "providers.model_spec", top="lionhub")
    return hits


def test_the_core_module_defines_only_the_vocabulary_and_the_forward():
    assert _defined(PROVIDERS) == KEPT | FORWARD


def test_the_forward_serves_exactly_what_the_hub_module_defines():
    forwarded = _literal(PROVIDERS, "_MODEL_SPEC_NAMES")
    exported = set(_literal(PROVIDERS, "__all__"))
    assert len(exported) == 17
    assert exported - forwarded == {"EFFORT_LEVELS", "normalize_effort", "split_effort_suffix"}
    assert not forwarded & KEPT
    # ``_overlap`` is a module-level check the hub module deletes once it has run.
    assert not forwarded & HUB_ONLY
    assert forwarded == _defined(MODEL_SPEC) - {"__all__", "_overlap"} - HUB_ONLY


def test_no_core_module_imports_a_moved_name():
    files = [path for path in sorted((ROOT / "lionagi").rglob("*.py")) if path.name != "_moved.py"]
    imodel = ROOT / "lionagi" / "service" / "imodel.py"
    # The scan reaches the core's one importer of the kept grammar, so an empty result counts.
    assert imodel in files
    assert package_imports(imodel, "service.providers.split_effort_suffix")
    hits = [hit for path in files for hit in _moved_imports(path)]
    assert hits == [], hits


def test_the_scan_sees_each_form_of_a_moved_import_and_passes_the_kept_names():
    probe = ROOT / "lionagi" / "service" / "connections" / "_probe.py"
    source = (
        "from ..providers import PROVIDER_EFFORT_KWARG\n"
        "from lionagi.service.providers import _clamp_claude_effort\n"
        "from lionagi.service import _model_spec\n"
        "import lionhub.providers.model_spec\n"
        "from lionhub.providers.model_spec import BACKENDS\n"
        "importlib.import_module('lionagi.service._model_spec')\n"
        "def local():\n"
        "    from ..providers import parse_model_spec\n"
        "from ..providers import normalize_effort, split_effort_suffix\n"
        "from lionhub.providers import model_specs\n"
        "from ..providers import EFFORT_LEVELS\n"
        "from importlib import import_module as load\n"
        "load('lionagi.service._model_spec')\n"
        "__import__('lionhub.providers.model_spec')\n"
        "from ..providers import EFFORT_LEVELS, PROVIDER_EFFORT_KWARG, BACKENDS\n"
    )
    hits = _moved_imports(probe, source)
    where = "lionagi/service/connections/_probe.py"
    assert hits == [
        f"{where}:15: lionagi.service.providers.BACKENDS",
        f"{where}:1: lionagi.service.providers.PROVIDER_EFFORT_KWARG",
        f"{where}:15: lionagi.service.providers.PROVIDER_EFFORT_KWARG",
        f"{where}:2: lionagi.service.providers._clamp_claude_effort",
        f"{where}:8: lionagi.service.providers.parse_model_spec",
        f"{where}:3: lionagi.service._model_spec",
        f"{where}:6: lionagi.service._model_spec",
        f"{where}:13: lionagi.service._model_spec",
        f"{where}:4: lionhub.providers.model_spec",
        f"{where}:5: lionhub.providers.model_spec",
        f"{where}:14: lionhub.providers.model_spec",
    ], hits
