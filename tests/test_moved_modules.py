"""Every module that moved out of lionagi keeps its old import path until its removal release.

The table is ``lionagi._moved.MOVED``; ``CONTRACTS`` (tests/_moved_contracts_test_support.py)
declares the same rows by hand, and a test compares the two. What each row promises (names,
shared values, state read through either name, cold import orders) is read from its contract.
For every module under each moved package these tests check that the old name imports, that it is the same module object as the new
name, that it warns once and points the warning at the importing code, that the
removal release is still ahead of this version, that data naming a moved Element
class by either path loads in a fresh process and saves under the new path, that the
class-path allow-list adds only the moved packages' new prefixes to ``lionagi.``, that no
source file in lionagi or lionhub imports an old name, and that the CHANGELOG names every
move.
"""

from __future__ import annotations

import ast
import importlib
import json
import pickle
import pkgutil
import re
import subprocess
import sys
import warnings
from dataclasses import replace
from pathlib import Path
from types import ModuleType

import pytest

from lionagi import _moved
from lionagi.version import __version__
from scripts.check_feature_boundaries import Scanner
from tests._moved_contracts_test_support import (
    COLD_ORDERS,
    CONTRACTS,
    MoveContract,
    assert_cold_ok,
    assert_contracts_match_moved,
    contract_for,
    own_public_callables,
    private_name_gaps,
    public_name_gaps,
    readme_gaps,
    readme_rows,
    run_cold_case,
)

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOTS = (
    ROOT / "lionagi",
    ROOT / "lionhub" / "src" / "lionhub",
    ROOT / "apps" / "studio" / "backend" / "src" / "lionagi_studio",
)
APP_ROOT = SOURCE_ROOTS[2]

# The move of lionagi.studio leaves these three packages in core. Modules that moved out of
# lionagi.studio to the hub keep their own rows (lionagi.studio.services.runs and the rest),
# and an old name is imported through its parents, so the parents must import without the
# Studio application installed. Two are empty; lionagi.studio.operator only forwards the
# three names the application's Operator package exports. Every other old name under
# lionagi.studio is served from lionagi_studio.
KEPT_PARENTS = frozenset({"lionagi.studio", "lionagi.studio.operator", "lionagi.studio.services"})
EMPTY_KEPT_PARENTS = ("__init__.py", "services/__init__.py")


def _release(text: str) -> tuple[int, ...]:
    match = re.match(r"(\d+)\.(\d+)\.(\d+)", text)
    assert match, f"not a release number: {text!r}"
    return tuple(int(part) for part in match.groups())


def _inner_rows(row: MoveContract) -> list[MoveContract]:
    """Contracts whose new package sits inside ``row``'s new package."""
    return [other for other in CONTRACTS if other.new.startswith(row.new + ".")]


def _module_pairs() -> list[tuple[str, str]]:
    pairs = []
    for row in CONTRACTS:
        package = importlib.import_module(row.new)
        names = [row.new]
        if row.kind == "package":  # a lone module has no submodules
            names += [info.name for info in pkgutil.walk_packages(package.__path__, row.new + ".")]
        # A package moved inside this one is paired under its own row, by the name it had.
        inner = tuple(other.new for other in _inner_rows(row))
        names = [n for n in names if not any(n == p or n.startswith(p + ".") for p in inner)]
        pairs += [(row.old + name[len(row.new) :], name) for name in sorted(names)]
    return pairs


PAIRS = _module_pairs()
# The pairs whose old name is served as the new module (every pair but a kept parent).
ALIASED_PAIRS = [(old, new) for old, new in PAIRS if old not in KEPT_PARENTS]


def test_the_table_has_moves_and_every_package_has_modules():
    assert CONTRACTS
    for row in CONTRACTS:
        assert any(new == row.new for _, new in PAIRS), row
    assert len(PAIRS) > len(CONTRACTS)


@pytest.mark.parametrize(
    ("old", "new", "descendant"),
    [
        ("lionagi.agent", "lionhub.agent", "factory"),
        ("lionagi.tools", "lionhub.tools", "coding"),
        ("lionagi.casts", "lionhub.agent.casts", "pattern"),
    ],
)
def test_moved_package_row_resolves_existing_and_new_only_descendants(old, new, descendant):
    package = next(row for row in CONTRACTS if row.old == old)
    old_child = f"{old}.{descendant}"
    new_child = f"{new}.{descendant}"
    assert contract_for(old_child, CONTRACTS) is package
    assert _moved.resolve(old_child) == new_child
    assert importlib.import_module(old_child) is importlib.import_module(new_child)
    new_only = f"{old}.__new_only_probe__"
    assert _moved.resolve(new_only) == f"{new}.__new_only_probe__"


def test_the_contracts_declare_exactly_the_moved_rows():
    assert_contracts_match_moved(CONTRACTS, _moved.MOVED)


def test_external_hooks_move_uses_the_declared_compatibility_releases():
    row = next(row for row in _moved.MOVED if row.old == "lionagi.hooks.external")
    assert row == _moved.Moved(
        "lionagi.hooks.external", "lionhub.hooks.external", "0.38.0", "2.0.0"
    )


def test_importing_core_hooks_does_not_load_external_adapter():
    script = "\n".join(
        (
            "import sys, warnings",
            "import lionagi.hooks",
            "assert 'lionhub.hooks.external' not in sys.modules",
            "with warnings.catch_warnings(record=True) as caught:",
            "    warnings.simplefilter('always')",
            "    import lionagi.hooks.external as old",
            "import lionhub.hooks.external as new",
            "assert old is new",
            "assert 'lionhub.hooks.external' in sys.modules",
            "items = [w for w in caught if issubclass(w.category, DeprecationWarning)]",
            "assert len(items) == 1",
            "assert items[0].filename == '<string>'",
        )
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=ROOT,
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_casts_move_uses_the_declared_compatibility_releases():
    row = next(row for row in _moved.MOVED if row.old == "lionagi.casts")
    assert row == _moved.Moved("lionagi.casts", "lionhub.agent.casts", "0.38.0", "2.0.0")


def test_the_row_comparison_fails_for_a_missing_or_an_extra_contract():
    # Local copies only: the real contracts and the real table are never changed.
    contracts = list(CONTRACTS)
    assert_contracts_match_moved(contracts, _moved.MOVED)

    dropped = contracts.pop()
    with pytest.raises(AssertionError, match="with no contract") as missing:
        assert_contracts_match_moved(contracts, _moved.MOVED)
    assert dropped.old in str(missing.value)

    contracts.append(dropped)
    extra = replace(dropped, old="lionagi.invented", new="lionhub.invented")
    with pytest.raises(AssertionError, match="no row in MOVED") as surplus:
        assert_contracts_match_moved([*contracts, extra], _moved.MOVED)
    assert extra.old in str(surplus.value)

    # A row whose new name differs is both at once: its pair has no contract, and the
    # contract's pair has no row.
    changed = replace(dropped, new=dropped.new + "_elsewhere")
    with pytest.raises(AssertionError, match="with no contract"):
        assert_contracts_match_moved([*contracts[:-1], changed], _moved.MOVED)

    with pytest.raises(AssertionError, match="more than one contract"):
        assert_contracts_match_moved([*contracts, dropped], _moved.MOVED)


def test_each_contract_kind_describes_its_new_module():
    for contract in CONTRACTS:
        module = importlib.import_module(contract.new)
        assert hasattr(module, "__path__") == (contract.kind == "package"), contract.old
        if contract.kind == "value-only":
            assert own_public_callables(module, contract.new) == [], contract.old


README = ROOT / "lionhub" / "README.md"


def test_the_readme_tables_agree_with_the_contracts():
    text = README.read_text(encoding="utf-8")
    assert readme_rows(text), "the README lists no moved import"
    assert readme_gaps(text, CONTRACTS) == []


@pytest.mark.parametrize("column", ["old", "current"])
def test_the_readme_check_fails_when_one_cell_is_stale(column):
    text = README.read_text(encoding="utf-8")
    old, new = readme_rows(text)[-1]
    line = f"| `{old}` | `{new}` |"
    assert text.count(line) == 1
    stale = f"| `{old}x` | `{new}` |" if column == "old" else f"| `{old}` | `{new}x` |"
    changed = text.replace(line, stale)
    assert changed != text
    assert readme_gaps(text, CONTRACTS) == []
    gaps = readme_gaps(changed, CONTRACTS)
    assert len(gaps) == 1 and old in gaps[0], gaps


@pytest.mark.parametrize(("old", "new"), ALIASED_PAIRS, ids=[old for old, _ in ALIASED_PAIRS])
def test_old_name_is_the_new_module_and_warns_once(old, new):
    parent = old.rpartition(".")[0]
    if _moved.resolve(parent) is not None:
        importlib.import_module(parent)
    sys.modules.pop(old, None)
    target = importlib.import_module(new)

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        module = importlib.import_module(old)
        again = importlib.import_module(old)

    assert module is target
    assert again is target
    assert sys.modules[old] is target
    assert target.__spec__.name == new
    assert target.__name__ == new

    deprecations = [w for w in caught if issubclass(w.category, DeprecationWarning)]
    assert len(deprecations) == 1, [str(w.message) for w in deprecations]
    message = str(deprecations[0].message)
    row = _moved._row(old)
    assert old in message and new in message and row.removed_in in message
    assert message.endswith(_moved.HUB_STAYS)
    assert deprecations[0].filename == __file__


def test_import_statement_warning_points_at_the_importing_line():
    old, new = PAIRS[0]
    sys.modules.pop(old, None)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        exec(f"import {old}", {"__name__": "user_code"})  # noqa: S102
    deprecations = [w for w in caught if issubclass(w.category, DeprecationWarning)]
    assert len(deprecations) == 1
    assert deprecations[0].filename == "<string>"
    assert sys.modules[old] is sys.modules[new]


def test_objects_are_shared_and_pickles_naming_the_old_path_load():
    checked = {row.old: 0 for row in CONTRACTS}
    for old, new in ALIASED_PAIRS:
        importlib.import_module(old)
        assert sys.modules[old] is sys.modules[new]
        module = sys.modules[new]
        contract = contract_for(old, CONTRACTS)
        # A module whose only definitions are private is checked through the private names its
        # contract declares; every other module through its public definitions.
        private_subjects = contract.private_names if not contract.public_names else frozenset()
        for name, obj in vars(module).items():
            if name.startswith("_") and name not in private_subjects:
                continue
            if getattr(obj, "__module__", None) != new:
                continue
            if getattr(obj, "__qualname__", None) != name:
                continue
            # Protocol 0 writes module names as text lines, so the rename is byte-safe.
            payload = pickle.dumps(obj, protocol=0).replace(new.encode(), old.encode())
            assert old.encode() in payload
            assert pickle.loads(payload) is obj  # noqa: S301
            checked[contract_for(old, CONTRACTS).old] += 1
    # A value-only module deliberately exports values rather than pickleable definitions.
    # Any other row without a callable subject still fails this population check.
    value_only = [row for row in CONTRACTS if row.kind == "value-only"]
    for row in value_only:
        assert {name for name, _ in row.expected_values} <= vars(
            importlib.import_module(row.new)
        ).keys()
    assert all(count for old, count in checked.items() if old not in {r.old for r in value_only}), (
        checked
    )
    assert all(checked[row.old] == 0 for row in value_only), checked


def _moved_element_classes() -> list[tuple[str, type]]:
    from lionagi.protocols.generic.element import Element

    found = []
    for old, new in PAIRS:
        for obj in vars(importlib.import_module(new)).values():
            if isinstance(obj, type) and issubclass(obj, Element) and obj.__module__ == new:
                found.append((old, obj))
    return found


ELEMENT_CLASSES = _moved_element_classes()


def _work_form(cls: type) -> object:
    field_spec = importlib.import_module(cls.__module__).FieldSpec
    # The field is given in its saved form, as a form loaded from storage holds it, so the
    # nested element's metadata names its class too.
    field = field_spec(name="amount", type="int").to_dict()
    return cls(title="intake", fields={"amount": field})


# One instance of every Element subclass a moved module defines. Element data names its
# class by module path (metadata["lion_class"]), so each one is loaded below from data
# naming either path.
SAMPLES = {
    "lionhub.orchestration.work.form.FieldSpec": lambda cls: cls(name="amount", type="int"),
    "lionhub.orchestration.work.form.WorkForm": _work_form,
    "lionhub.orchestration.scheduler.signals.ScheduleRunSucceeded": lambda cls: cls(),
    "lionhub.orchestration.scheduler.signals.ScheduleRunFailed": lambda cls: cls(),
    "lionhub.orchestration.scheduler.signals.ScheduleRunCancelled": lambda cls: cls(),
    "lionhub.tools.base.Resource": lambda cls: cls(
        content={"prompt": {"metadata": {"label": "nested prompt metadata"}}},
        metadata={"nested": {"label": "nested resource metadata"}},
    ),
    "lionhub.tools.base.Prompt": lambda cls: cls(
        content="prompt", metadata={"nested": {"label": "nested resource metadata"}}
    ),
}

# Runs in a fresh interpreter, where nothing from lionhub is imported until the data
# names it: a process that already imported the class resolves it from sys.modules and
# would pass whatever the allow-list says.
_LOAD_IN_FRESH_PROCESS = """
import importlib, json, sys
from lionagi.protocols.generic.element import Element
text, how, target = sys.argv[1:4]
cold = not any(name == "lionhub" or name.startswith("lionhub.") for name in sys.modules)
try:
    if how == "from_dict":
        obj = Element.from_dict(json.loads(text))
    else:
        module, _, name = target.rpartition(".")
        obj = getattr(importlib.import_module(module), name).model_validate(json.loads(text))
    result = {"class": type(obj).__module__ + "." + type(obj).__qualname__, "json": obj.to_json()}
except Exception as exc:
    result = {"error": type(exc).__name__ + ": " + str(exc)}
result["cold"] = cold
result["lionhub_after"] = sorted(
    name for name in sys.modules if name == "lionhub" or name.startswith("lionhub.")
)
print(json.dumps(result))
"""


def _load_in_fresh_process(text: str, how: str, target: str = "") -> dict:
    proc = subprocess.run(  # noqa: S603 -- this interpreter, a fixed script
        [sys.executable, "-c", _LOAD_IN_FRESH_PROCESS, text, how, target],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc.returncode == 0, proc.stderr[-2000:]
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_every_moved_element_class_has_a_sample():
    assert {f"{cls.__module__}.{cls.__qualname__}" for _, cls in ELEMENT_CLASSES} == set(SAMPLES)


def test_the_form_sample_nests_an_element_that_names_its_class():
    # The test below rewrites every class path in the data, the nested one included, and
    # expects each to be saved under the new path again.
    cls = next(cls for _, cls in ELEMENT_CLASSES if cls.__qualname__ == "WorkForm")
    saved = json.loads(SAMPLES[f"{cls.__module__}.WorkForm"](cls).to_json())
    assert saved["fields"]["amount"]["metadata"]["lion_class"] == f"{cls.__module__}.FieldSpec"


@pytest.mark.parametrize(
    ("old", "cls"), ELEMENT_CLASSES, ids=[cls.__qualname__ for _, cls in ELEMENT_CLASSES]
)
def test_moved_element_data_loads_in_a_fresh_process_under_either_path(old, cls):
    new = cls.__module__
    path = f"{new}.{cls.__qualname__}"
    text = SAMPLES[path](cls).to_json()
    expected = json.loads(text)
    old_text = text.replace(f'"{new}.', f'"{old}.')
    assert old_text.count(f'"{old}.') == text.count(f'"{new}.') > 0

    for data in (text, old_text):
        result = _load_in_fresh_process(data, "from_dict")
        assert result["cold"], "lionhub was imported before the data was read"
        assert "error" not in result, result["error"]
        assert result["class"] == path
        assert json.loads(result["json"]) == expected

    # Metadata written before the move names the old path; the class accepts it as its own.
    result = _load_in_fresh_process(old_text, "model_validate", path)
    assert "error" not in result, result["error"]
    assert json.loads(result["json"]) == expected


@pytest.mark.parametrize(
    "module",
    [
        # Names that share letters with an allowed prefix but not the prefix itself.
        "lionhubx.orchestration.work.form",
        "lionhub_x.orchestration.work.form",
        # lionhub code outside the moved packages: the top-level package and a sibling.
        "lionhub",
        "lionhub.canon.work.form",
    ],
)
def test_a_path_outside_the_allowed_prefixes_is_refused_in_a_fresh_process(module):
    _, cls = ELEMENT_CLASSES[0]
    new = cls.__module__
    text = SAMPLES[f"{new}.{cls.__qualname__}"](cls).to_json()
    outside = text.replace(f'"{new}.', f'"{module}.')
    assert outside != text

    result = _load_in_fresh_process(outside, "from_dict")
    assert result["cold"]
    assert "register_type_prefix" in result["error"], result
    assert result["lionhub_after"] == []


@pytest.mark.parametrize(
    "path",
    [
        "lionhub..orchestration.work.form.WorkForm",
        "lionhub.orchestration..work.form.WorkForm",
        ".lionhub.orchestration.work.form.WorkForm",
    ],
)
def test_a_malformed_lionhub_path_is_refused_before_anything_is_imported(path):
    _, cls = ELEMENT_CLASSES[0]
    name = f"{cls.__module__}.{cls.__qualname__}"
    text = SAMPLES[name](cls).to_json()
    malformed = text.replace(json.dumps(name), json.dumps(path), 1)
    assert malformed != text

    result = _load_in_fresh_process(malformed, "from_dict")
    assert result["cold"]
    assert "not a dotted class path" in result["error"], result
    assert result["lionhub_after"] == []


def test_the_allow_list_adds_only_the_moved_packages_to_lionagi():
    # Data may import a module under a moved package's new prefix (ADR-0001 Amendment 2)
    # because the finder serves every module under that prefix by its old lionagi name,
    # which "lionagi." already admits; the old-name tests above import each one that way.
    # Any other prefix would reach code no lionagi name reaches and needs its own decision.
    from lionagi.ln._utils import _DEFAULT_ALLOWED_PREFIXES

    added = _DEFAULT_ALLOWED_PREFIXES - {"lionagi."}
    moved = {f"{row.new}." for row in _moved.MOVED}
    assert added
    assert added <= moved
    assert all(any(prefix.startswith(a) for a in added) for prefix in moved)


# A module that moved on its own (one file, not a package) is a row of the table too. Its old
# name sits inside a package that stays in lionagi/, so the finder must serve it while that
# package is still on disk.
MODULE_CONTRACTS = tuple(row for row in CONTRACTS if row.kind == "module")
# The modules that moved into the core, not into lionhub.
CORE_MODULE_CONTRACTS = tuple(row for row in MODULE_CONTRACTS if row.new.startswith("lionagi."))
VALUE_ONLY_CONTRACTS = tuple(row for row in CONTRACTS if row.kind == "value-only")


def _old_name(contract: MoveContract) -> str:
    return contract.old


@pytest.mark.parametrize("contract", MODULE_CONTRACTS, ids=_old_name)
def test_an_old_module_name_warns_once_and_is_the_new_module(contract):
    old, new = contract.old, contract.new
    sys.modules.pop(old, None)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        module = importlib.import_module(old)
    deprecations = [w for w in caught if issubclass(w.category, DeprecationWarning)]
    assert len(deprecations) == 1, [str(w.message) for w in deprecations]
    assert new in str(deprecations[0].message)
    assert deprecations[0].filename == __file__
    assert module is importlib.import_module(new)
    assert sys.modules[old] is module


@pytest.mark.parametrize("contract", MODULE_CONTRACTS, ids=_old_name)
def test_every_public_object_of_a_moved_module_is_the_same_object_under_the_old_name(contract):
    old, new = contract.old, contract.new
    module = importlib.import_module(new)
    public = own_public_callables(module, new)
    # Naming some of what the module offers keeps this check from passing on a module that
    # defines nothing; every public callable the module does define is checked below. A module
    # whose only definitions are private names them as private names, checked the same way.
    assert contract.public_names or contract.private_names
    assert public_name_gaps(contract, module) == []
    assert private_name_gaps(contract, module) == []
    for name in sorted({*public, *contract.private_names}):
        namespace: dict = {}
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            exec(f"from {old} import {name}", namespace)  # noqa: S102
        assert namespace[name] is getattr(module, name), name


@pytest.mark.parametrize(
    ("old_module", "name", "owner"),
    [
        (
            "lionhub.serve.daemon.services.admin",
            "_PS_SNAPSHOT_CACHE",
            "lionhub.orchestration.scheduler.liveness",
        ),
        (
            "lionhub.serve.daemon.services.admin",
            "_PS_SNAPSHOT_METRICS",
            "lionhub.orchestration.scheduler.liveness",
        ),
        (
            "lionhub.serve.daemon.services.admin",
            "_PS_SNAPSHOT_SEQUENCE",
            "lionhub.orchestration.scheduler.liveness",
        ),
    ],
)
def test_runtime_reassigned_state_is_only_bound_on_its_owner(old_module, name, owner):
    old = importlib.import_module(old_module)
    canonical = importlib.import_module(owner)
    with pytest.raises(AttributeError):
        getattr(old, name)
    assert hasattr(canonical, name)


def test_a_moved_module_keeps_the_logger_name_it_had():
    module = importlib.import_module("lionagi.service.accounts._secret_resolution")
    assert module.logger.name == "lionagi.providers._secret_resolution"


@pytest.mark.parametrize(
    ("module_name", "logger_attr", "logger_name"),
    [
        ("lionhub.agent.context_fold", "logger", "lionagi.agent.context_fold"),
        ("lionhub.agent.factory", "logger", "lionagi.agent.factory"),
        ("lionhub.agent.hooks", "logger", "lionagi.agent.hooks"),
        ("lionhub.agent.nudge", "logger", "lionagi.agent.nudge"),
        ("lionhub.agent.permissions", "logger", "lionagi.agent.permissions"),
        ("lionhub.agent.settings", "logger", "lionagi.agent.settings"),
        ("lionhub.hooks.external", "logger", "lionagi.hooks.external"),
        ("lionhub.lndl.middle.lndl_middle", "logger", "lionagi.operations.lndl_middle.lndl_middle"),
        ("lionhub.orchestration.dispatch.outbox", "_log", "lionagi.dispatch.outbox"),
        ("lionhub.orchestration.engines.coding", "logger", "lionagi.engines"),
        ("lionhub.orchestration.engines.engine", "logger", "lionagi.engines"),
        ("lionhub.orchestration.engines.hypothesis", "logger", "lionagi.engines"),
        ("lionhub.orchestration.patterns", "logger", "lionagi.orchestration.patterns"),
        ("lionhub.orchestration.runs", "_log", "lionagi.cli"),
        (
            "lionhub.orchestration.scheduler.db_maintenance",
            "_log",
            "lionagi.studio.services.db_maintenance",
        ),
        ("lionhub.orchestration.scheduler.engine", "_log", "lionagi.studio.scheduler.engine"),
        ("lionhub.orchestration.scheduler.github", "_log", "lionagi.studio.scheduler.github"),
        ("lionhub.orchestration.scheduler.lifecycle", "_log", "lionagi.studio.services.lifecycle"),
        ("lionhub.orchestration.scheduler.liveness", "_log", "lionagi.studio.services.admin"),
        (
            "lionhub.orchestration.scheduler.scheduler_state",
            "_log",
            "lionagi.studio.services.scheduler_state",
        ),
        ("lionhub.orchestration.scheduler.signals", "_log", "lionagi.studio.scheduler.signals"),
        (
            "lionhub.orchestration.scheduler.subprocess",
            "_log",
            "lionagi.studio.scheduler.subprocess",
        ),
        (
            "lionhub.orchestration.scheduler.terminal_reconciliation",
            "logger",
            "lionagi.studio.services.terminal_reconciliation",
        ),
        ("lionhub.orchestration.scheduler.worker", "_log", "lionagi.studio.scheduler.worker"),
        ("lionhub.orchestration.state_store", "_log", "lionagi.studio.services._db"),
        ("lionhub.providers.ag2.agent", "logger", "lionagi.providers.ag2.agent"),
        ("lionhub.providers.ag2.groupchat", "logger", "lionagi.providers.ag2.groupchat"),
        ("lionhub.providers.ag2.nlip", "logger", "lionagi.providers.ag2.nlip"),
        (
            "lionhub.providers.anthropic.accounts._ledger",
            "_LOGGER",
            "lionagi.service.accounts._ledger",
        ),
        ("lionhub.providers.anthropic.messages", "logger", "lionagi.providers.anthropic.messages"),
        ("lionhub.providers.ollama.chat", "logger", "lionagi.providers.ollama.chat"),
        ("lionhub.providers.ollama.generate", "logger", "lionagi.providers.ollama.generate"),
        (
            "lionhub.providers.openai._codex_profile",
            "logger",
            "lionagi.providers.openai._codex_profile",
        ),
        ("lionhub.serve.cli._notify_outcomes", "logger", "lionagi.cli._notify_outcomes"),
        ("lionhub.serve.cli.orchestrate._notify", "logger", "lionagi.cli.orchestrate._notify"),
        ("lionhub.serve.cli.orchestrate.flow", "logger", "lionagi.cli.orchestrate.flow"),
        ("lionhub.serve.daemon.services._io", "_log", "lionagi.studio.services._io"),
        ("lionhub.serve.daemon.services.launches", "_log", "lionagi.studio.services.launches"),
        ("lionhub.serve.daemon.services.run_resume", "_log", "lionagi.studio.services.run_resume"),
        ("lionhub.serve.daemon.services.schedules", "_log", "lionagi.studio.services.schedules"),
        ("lionhub.serve.mcp.jobs", "_log", "lionagi.mcp.jobs"),
        ("lionhub.serve.mirror", "_log", "lionagi.cli.mirror"),
        ("lionhub.tools.coding", "logger", "lionagi.tools.coding"),
        (
            "lionhub.tools.communication.messenger",
            "logger",
            "lionagi.tools.communication.messenger",
        ),
        ("lionhub.tools.khive_injection", "logger", "lionagi.tools.khive_injection"),
    ],
)
def test_moved_loggers_keep_their_original_names(module_name, logger_attr, logger_name):
    module = importlib.import_module(module_name)
    assert getattr(module, logger_attr).name == logger_name


@pytest.mark.parametrize("contract", CORE_MODULE_CONTRACTS, ids=_old_name)
def test_a_module_moved_into_the_core_keeps_its_own_row_after_its_package_moved(contract):
    old, new = contract.old, contract.new
    # The package around each of these modules later moved to lionhub as a whole. The longer,
    # module-level row still wins for the module's own name, and only for it.
    assert not _moved.still_on_disk("lionagi.providers")
    assert not _moved.still_on_disk(old)
    assert _moved.resolve(old) == new
    hub_twin = "lionhub.providers" + old[len("lionagi.providers") :]
    assert _moved.resolve(old + "x") == hub_twin + "x"
    assert _moved.resolve("lionagi.providers") == "lionhub.providers"
    assert _moved.resolve("lionagi.providers.errors") == "lionhub.providers.errors"
    finder = next(f for f in sys.meta_path if getattr(f, "lionagi_moved", False))
    spec = finder.find_spec(old)
    assert spec is not None
    assert spec.submodule_search_locations is None
    package = finder.find_spec("lionagi.providers")
    assert package is not None
    assert package.submodule_search_locations is not None


def test_a_lazy_type_naming_the_old_chat_schema_module_resolves_to_the_same_class():
    # Provider configs name their request model as a "module:Class" string, which reaches the
    # module through importlib, so a string written against the old name must keep working.
    from lionagi.service.connections.provider_config import LazyType

    old = "lionagi.providers.openai._chat_schemas"
    new = "lionhub.providers._chat_schemas"
    sys.modules.pop(old, None)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        resolved = LazyType(f"{old}:OpenAIChatCompletionsRequest").resolve()
    assert resolved is importlib.import_module(new).OpenAIChatCompletionsRequest
    assert any(issubclass(w.category, DeprecationWarning) and new in str(w.message) for w in caught)


def test_reload_through_the_old_name_keeps_the_real_spec():
    old, new = PAIRS[0]
    module = importlib.import_module(old)
    assert importlib.reload(module) is sys.modules[new]
    assert module.__spec__.name == new
    assert module.__name__ == new


def _run_fresh(code: str, env: dict[str, str] | None = None) -> str:
    proc = subprocess.run(  # noqa: S603 -- this interpreter, a fixed program
        [sys.executable, "-c", code],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=120,
        env=env,
    )
    assert proc.returncode == 0, proc.stdout[-2000:] + proc.stderr[-2000:]
    return proc.stdout


_COLD_CASES = [
    pytest.param(contract, order, id=f"{contract.old}-{order}")
    for contract in MODULE_CONTRACTS
    for order in contract.cold_orders
]
_VALUE_ONLY_COLD_CASES = [
    pytest.param(contract, order, id=f"{contract.old}-{order}")
    for contract in VALUE_ONLY_CONTRACTS
    for order in contract.cold_orders
]


def _cold_environment(home: Path) -> dict[str, str]:
    """The isolated environment of a value-only run, with its state directories under ``home``."""
    return {
        **_isolated_environment(home),
        "LIONAGI_HOME": str(home / "lionagi"),
        "TMPDIR": str(home),
    }


@pytest.mark.parametrize(("contract", "order"), _COLD_CASES)
def test_a_moved_module_keeps_its_identity_in_either_cold_import_order(contract, order):
    assert_cold_ok(run_cold_case(contract, order, root=ROOT))


@pytest.mark.parametrize(("contract", "order"), _VALUE_ONLY_COLD_CASES)
def test_a_constant_only_module_keeps_values_and_patches_in_either_cold_order(
    contract, order, tmp_path
):
    result = run_cold_case(
        contract,
        order,
        root=ROOT,
        workdir=tmp_path,
        base_environment=_cold_environment(tmp_path),
    )
    assert_cold_ok(result)


# A value-only module written under a temporary directory, with a row of its own that the
# child interpreter adds to the table, so the general runner is driven without a real move.
_SYNTHETIC_CONSTANTS = (
    "import os\n\n"
    'SYNTHETIC_LIMIT: int = int(os.environ["SYNTHETIC_LIMIT_CHARS"])\n'
    'SYNTHETIC_LABEL: str = "alpha"\n'
)


def _synthetic_value_only(tmp_path: Path) -> tuple[MoveContract, Path]:
    site = tmp_path / "site"
    package = site / "synthetic_hub"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "constants.py").write_text(_SYNTHETIC_CONSTANTS, encoding="utf-8")
    contract = MoveContract(
        old="lionagi._synthetic_constants",
        new="synthetic_hub.constants",
        kind="value-only",
        expected_values=(("SYNTHETIC_LABEL", "alpha"), ("SYNTHETIC_LIMIT", 41)),
        environment=(("SYNTHETIC_LIMIT_CHARS", "41"),),
    )
    return contract, site


def _run_synthetic(contract, site, order, tmp_path, **options):
    return run_cold_case(
        contract,
        order,
        root=ROOT,
        workdir=tmp_path,
        base_environment=_cold_environment(tmp_path),
        extra_roots=(site,),
        register_row=True,
        **options,
    )


@pytest.mark.parametrize("order", COLD_ORDERS)
def test_a_synthetic_value_only_contract_passes_the_general_runner_in_both_orders(order, tmp_path):
    contract, site = _synthetic_value_only(tmp_path)
    assert contract.cold_orders == COLD_ORDERS
    assert_cold_ok(_run_synthetic(contract, site, order, tmp_path))


# Each case breaks one thing the runner checks, so a pass above is not a pass of nothing.
_SYNTHETIC_FAILURES = {
    "changed-value": (
        lambda c: replace(c, expected_values=(c.expected_values[0], ("SYNTHETIC_LIMIT", 42))),
        "'value'",
    ),
    "changed-type": (
        lambda c: replace(c, expected_values=(c.expected_values[0], ("SYNTHETIC_LIMIT", "41"))),
        "'type'",
    ),
    # The module still defines SYNTHETIC_LIMIT; the contract no longer declares it.
    "deleted-declaration": (
        lambda c: replace(c, expected_values=c.expected_values[:1]),
        "'constants'",
    ),
    # The contract declares a constant the module does not define.
    "undefined-declaration": (
        lambda c: replace(c, expected_values=(*c.expected_values, ("SYNTHETIC_MISSING", 1))),
        "'constants'",
    ),
}


@pytest.mark.parametrize("case", _SYNTHETIC_FAILURES)
def test_the_general_runner_fails_a_synthetic_value_only_contract_that_is_wrong(case, tmp_path):
    contract, site = _synthetic_value_only(tmp_path)
    broken, marker = _SYNTHETIC_FAILURES[case]
    result = _run_synthetic(broken(contract), site, "old-first", tmp_path)
    assert result.returncode != 0
    assert "AssertionError" in result.stderr and marker in result.stderr, result.stderr[-1500:]


def test_the_general_runner_fails_a_module_that_comes_from_another_source_file(tmp_path):
    contract, site = _synthetic_value_only(tmp_path)
    decoy = tmp_path / "decoy" / "constants.py"
    decoy.parent.mkdir()
    decoy.write_text(_SYNTHETIC_CONSTANTS, encoding="utf-8")
    result = _run_synthetic(contract, site, "old-first", tmp_path, origin=decoy)
    assert result.returncode != 0
    assert "AssertionError" in result.stderr and "'origin'" in result.stderr, result.stderr[-1500:]


def test_a_declared_public_name_the_module_does_not_define_is_a_gap():
    module = ModuleType("synthetic_hub.definitions")

    def kept():
        """Defined by the module."""

    def dropped():
        """Defined by the module until it is deleted."""

    kept.__module__ = dropped.__module__ = module.__name__
    module.kept, module.dropped = kept, dropped
    contract = MoveContract(
        old="lionagi._synthetic_definitions",
        new=module.__name__,
        kind="module",
        public_names=frozenset({"kept", "dropped"}),
    )
    assert public_name_gaps(contract, module) == []

    del module.dropped
    assert public_name_gaps(contract, module) == ["dropped"]

    # A name the module only imports is not one it defines.
    module.dropped = json.dumps
    assert public_name_gaps(contract, module) == ["dropped"]


def test_a_contract_cannot_be_emptied_into_a_run_that_checks_nothing():
    contract = next(row for row in MODULE_CONTRACTS if row.public_names)
    # A module contract with no public names, no private names and no values is refused when
    # it is made, so no run is ever asked to check nothing.
    with pytest.raises(ValueError, match="names at least one definition"):
        replace(contract, public_names=frozenset(), private_names=frozenset())
    with pytest.raises(ValueError, match="names at least one definition"):
        MoveContract(old="lionagi._synthetic_empty", new="synthetic_hub.empty", kind="module")
    # The cold run refuses it as well, for a contract built around that check.
    package = next(row for row in CONTRACTS if row.kind == "package")
    with pytest.raises(ValueError, match="declares nothing"):
        run_cold_case(replace(package, cold_orders=("old-first",)), "old-first", root=ROOT)
    with pytest.raises(ValueError, match="value-only"):
        replace(VALUE_ONLY_CONTRACTS[0], expected_values=())


def test_a_module_contract_may_name_only_private_definitions():
    private_only = [row for row in MODULE_CONTRACTS if not row.public_names]
    assert [row.old for row in private_only] == ["lionagi.ln._paths", "lionagi._cli_worker_context"]
    for row in private_only:
        assert row.private_names
        module = importlib.import_module(row.new)
        assert private_name_gaps(row, module) == []

    module = ModuleType("synthetic_hub.private_definitions")

    def _helper():
        """Defined by the module."""

    _helper.__module__ = module.__name__
    module._helper = _helper
    contract = MoveContract(
        old="lionagi._synthetic_private",
        new=module.__name__,
        kind="module",
        private_names=frozenset({"_helper"}),
    )
    assert private_name_gaps(contract, module) == []
    # A private name the module only imports, or does not have, is a gap.
    module._helper = json.dumps
    assert private_name_gaps(contract, module) == ["_helper"]
    del module._helper
    assert private_name_gaps(contract, module) == ["_helper"]


# `python -m <old name>` runs a package's __main__ without importing it, through the
# loader's code (runpy, as `-m` does). MCP client configs start the server this way.
_SCRIPT_ROWS = [
    row
    for row in CONTRACTS
    if (ROOT / "lionhub" / "src" / Path(*row.new.split(".")) / "__main__.py").is_file()
]


@pytest.mark.parametrize("row", _SCRIPT_ROWS, ids=lambda row: row.old)
def test_an_old_package_with_a_main_module_still_runs_as_a_script(row):
    out = _run_fresh(
        "import importlib, runpy, sys\n"
        f"g = runpy.run_module({row.old!r}, run_name='not_main')\n"
        f"new = importlib.import_module({row.new!r})\n"
        f"print(g['__spec__'].name, g['__package__'], sys.modules[{row.old!r}] is new)\n"
    )
    assert out.split() == [f"{row.old}.__main__", row.old, "True"]


def test_some_moved_package_has_a_main_module():
    assert _SCRIPT_ROWS


# Two old names for one module, imported for the first time on two threads. The loader
# hooks pause each thread at a fixed point so the interleaving is the same on every run:
# the first thread is inside its load when the second starts its own. The second old name
# comes from an extra row for the same package, the shape later nested rows produce.
_TWO_OLD_NAMES_AT_ONCE = """
import importlib, sys, threading
from lionagi import _moved

row = next(row for row in _moved.MOVED if row.old == "lionagi.studio.scheduler")
twin = row.old + "_twin"
_moved.MOVED = _moved.MOVED + (_moved.Moved(twin, row.new, row.deprecated_in, row.removed_in),)
old, new = {old!r}, {new!r}
other = twin + old[len(row.old):]
moved = importlib.import_module(new)
importlib.import_module(old.rpartition(".")[0])
importlib.import_module(other.rpartition(".")[0])
assert old not in sys.modules and other not in sys.modules

first_inside, second_started, first_done = threading.Event(), threading.Event(), threading.Event()
create, execute = _moved._AliasLoader.create_module, _moved._AliasLoader.exec_module

def paused_create(loader, spec):
    module = create(loader, spec)
    if spec.name == other:
        second_started.set()
        assert first_done.wait(10)
    return module

def paused_execute(loader, module):
    if threading.current_thread().name == "first":
        first_inside.set()
        assert second_started.wait(10)
        execute(loader, module)
        first_done.set()
    else:
        execute(loader, module)

_moved._AliasLoader.create_module = paused_create
_moved._AliasLoader.exec_module = paused_execute
errors = []

def load(name):
    try:
        importlib.import_module(name)
    except BaseException as exc:
        errors.append(repr(exc))

first = threading.Thread(target=load, args=(old,), name="first")
second = threading.Thread(target=load, args=(other,), name="second")
first.start()
assert first_inside.wait(10)
second.start()
first.join(15)
second.join(15)
assert not first.is_alive() and not second.is_alive()
assert not errors, errors
assert sys.modules[old] is moved and sys.modules[other] is moved
print(moved.__spec__.name, moved.__name__)
"""


def test_two_old_names_imported_at_once_leave_the_module_spec_alone():
    package = next(row for row in CONTRACTS if row.old == "lionagi.studio.scheduler")
    old, new = next((o, n) for o, n in PAIRS if o == package.old + ".engine")
    out = _run_fresh(_TWO_OLD_NAMES_AT_ONCE.format(old=old, new=new))
    assert out.split() == [new, new]


# An old and a new name of one submodule, imported for the first time on two threads at once,
# forty times over. The old name reaches the new package through its top, and the package's
# __init__ imports the submodule, so without the retry in _moved most rounds fail with
# importlib's deadlock error on the old-name thread. The retry covers that thread only.
# importlib can also fail the thread importing the new name, on the new package's lock: it
# does the same for a package and its submodule imported at once with no old name involved,
# so the new-name thread may see that one error and no other.
_OLD_AND_NEW_AT_ONCE = """
import importlib, json, sys, threading, warnings
import lionagi

warnings.simplefilter("ignore")
old, new = {old!r}, {new!r}
packages = ({old_package!r}, {new_package!r})
errors = dict(old=[], new=[])

def load(barrier, name, side):
    barrier.wait()
    try:
        importlib.import_module(name)
    except BaseException as exc:
        errors[side].append([type(exc).__name__, str(exc)])

for _ in range(40):
    for name in [m for m in sys.modules if m in packages or m.startswith(tuple(p + "." for p in packages))]:
        del sys.modules[name]
    failed = len(errors["old"]) + len(errors["new"])
    barrier = threading.Barrier(2)
    threads = [threading.Thread(target=load, args=(barrier, n, side)) for n, side in ((new, "new"), (old, "old"))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(15)
    assert not any(thread.is_alive() for thread in threads)
    if len(errors["old"]) + len(errors["new"]) == failed:
        assert sys.modules[old] is sys.modules[new]
print(json.dumps(errors))
"""


def test_an_old_and_a_new_name_imported_at_once_both_load():
    row = _moved.MOVED[0]
    # The package's __init__ imports this submodule, which is what lets the two imports cross.
    old, new = row.old + ".patterns", row.new + ".patterns"
    assert (old, new) in PAIRS
    out = _run_fresh(
        _OLD_AND_NEW_AT_ONCE.format(old=old, new=new, old_package=row.old, new_package=row.new)
    )
    errors = json.loads(out)
    assert errors["old"] == [], errors
    package_lock = f"_ModuleLock({row.new!r})"
    assert all(kind == "_DeadlockError" and package_lock in text for kind, text in errors["new"]), (
        errors
    )


def test_a_python_without_the_private_deadlock_error_still_reports_import_errors():
    # The retry names a private importlib class. Without it, a failed import of a moved module
    # must still raise its own error rather than one from evaluating the except clause.
    out = _run_fresh(
        "import importlib._bootstrap as b\n"
        "del b._DeadlockError\n"
        "from lionagi import _moved\n"
        "assert _moved._DEADLOCK_ERROR == ()\n"
        "try:\n"
        "    _moved._import_new('lionhub.no_such_module')\n"
        "except ModuleNotFoundError as exc:\n"
        "    print(type(exc).__name__, exc.name)\n"
    )
    assert out.split() == ["ModuleNotFoundError", "lionhub.no_such_module"], out


def test_an_old_package_not_yet_imported_is_described_as_a_package():
    row = _moved.MOVED[0]
    out = _run_fresh(
        "import importlib.util, pkgutil, sys\n"
        "import lionagi\n"
        f"assert {row.old!r} not in sys.modules\n"
        f"spec = importlib.util.find_spec({row.old!r})\n"
        f"new = importlib.util.find_spec({row.new!r})\n"
        "assert list(spec.submodule_search_locations) == list(new.submodule_search_locations)\n"
        f"old_bytes = pkgutil.get_data({row.old!r}, '__init__.py')\n"
        f"assert old_bytes and old_bytes == pkgutil.get_data({row.new!r}, '__init__.py')\n"
        "print('ok')\n"
    )
    assert out.split() == ["ok"]


def _lionhub_modules_after(statement: str) -> list[str]:
    code = (
        f"import sys; {statement}; "
        "print(sorted(m for m in sys.modules if m == 'lionhub' or m.startswith('lionhub.')))"
    )
    proc = subprocess.run(  # noqa: S603 -- this interpreter, a fixed statement
        [sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, timeout=120
    )
    assert proc.returncode == 0, proc.stderr[-2000:]
    return ast.literal_eval(proc.stdout.strip().splitlines()[-1])


def test_importing_lionagi_imports_nothing_from_lionhub():
    # Old names resolve on demand, so the core alone loads no lionhub module. The second
    # import shows the same probe does see lionhub modules once an old name is imported.
    assert _lionhub_modules_after("import lionagi") == []
    old = _moved.MOVED[0].old
    assert _moved.resolve(old) in _lionhub_modules_after(f"import lionagi, {old}")


def test_finder_is_installed_once_and_first_on_the_import_path():
    finders = [f for f in sys.meta_path if getattr(f, "lionagi_moved", False)]
    assert len(finders) == 1
    _moved.install()
    assert [f for f in sys.meta_path if getattr(f, "lionagi_moved", False)] == finders
    assert sys.meta_path.index(finders[0]) < next(
        i for i, f in enumerate(sys.meta_path) if f is importlib.machinery.PathFinder
    )


def test_names_outside_the_table_are_left_to_the_normal_import_system():
    first = _moved.MOVED[0]
    assert _moved.resolve(first.old + "x") is None
    assert _moved.resolve("lionagi") is None
    assert _moved.resolve(first.old) == first.new
    assert _moved.resolve(first.old + ".a.b") == first.new + ".a.b"
    with pytest.raises(ModuleNotFoundError):
        importlib.import_module(first.old + ".no_such_module")


def test_a_package_moved_inside_another_has_one_module_under_every_name():
    # lionhub.orchestration holds lionhub.orchestration.engines, so the old orchestration
    # prefix also names the engines ("lionagi.orchestration.engines"), a name that never
    # existed. It imports as the same module object: left to the normal import system it
    # would load a second copy of the engines from the aliased parent package's path.
    nested = [(outer, inner) for outer in CONTRACTS for inner in _inner_rows(outer)]
    assert nested
    for outer, inner in nested:
        name = outer.old + inner.new[len(outer.new) :]
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            assert importlib.import_module(name) is importlib.import_module(inner.new)


@pytest.mark.parametrize(("old", "new"), ALIASED_PAIRS, ids=[old for old, _ in ALIASED_PAIRS])
def test_no_old_module_is_still_on_disk(old, new):
    assert old.startswith("lionagi.")
    assert not _moved.still_on_disk(old), f"{old} exists in lionagi/ and in {new}"


def test_the_kept_parents_hold_nothing_but_the_operator_forwarder():
    assert KEPT_PARENTS <= {old for old, _ in PAIRS}
    for name in KEPT_PARENTS:
        assert _moved.still_on_disk(name), name
    # The kept parents are the only module files left under lionagi/studio.
    studio = SOURCE_ROOTS[0] / "studio"
    files = sorted(p.relative_to(studio).as_posix() for p in studio.rglob("*.py"))
    assert files == ["__init__.py", "operator/__init__.py", "services/__init__.py"]
    for name in EMPTY_KEPT_PARENTS:
        assert (studio / name).read_text(encoding="utf-8") == "", name
    # The Operator parent holds a docstring, the forwarded names and the forwarder, so
    # importing it runs no import; it forwards exactly the names the moved package exports.
    tree = ast.parse((studio / "operator/__init__.py").read_text(encoding="utf-8"))
    assert [type(node).__name__ for node in tree.body] == ["Expr", "Assign", "FunctionDef"]
    assert tree.body[2].name == "__getattr__"
    forwarded = ast.literal_eval(tree.body[1].value.args[0])
    assert forwarded == set(importlib.import_module("lionagi_studio.operator").__all__)


def test_every_parent_the_application_row_would_serve_is_a_kept_file():
    """A hub module's old name imports through its parents. A parent the broad application row
    would serve must stay a file, or importing the hub module would need the application.
    Computed from the rows, so a row added later is held to it too."""

    def application(row):
        return row is not None and (row.new + ".").startswith("lionagi_studio.")

    needed = set()
    for row in _moved.MOVED:
        if application(row):
            continue
        parts = row.old.split(".")
        for end in range(2, len(parts)):
            parent = ".".join(parts[:end])
            if application(_moved._row(parent)):
                needed.add(parent)
    assert needed, "no hub row sits under the application row"
    assert needed == KEPT_PARENTS
    for parent in needed:
        assert _moved.still_on_disk(parent), parent


_BLOCK_THE_APPLICATION = (
    "import importlib.abc, sys\n"
    "class _Block(importlib.abc.MetaPathFinder):\n"
    "    def find_spec(self, fullname, path=None, target=None):\n"
    "        if fullname == 'lionagi_studio' or fullname.startswith('lionagi_studio.'):\n"
    "            raise ModuleNotFoundError(fullname, name=fullname)\n"
    "        return None\n"
    "sys.meta_path.insert(0, _Block())\n"
)


@pytest.mark.parametrize("operator_parent_kept", [True, False], ids=["kept", "removed"])
def test_the_old_redact_path_imports_without_the_application(operator_parent_kept):
    """The Operator parent is kept for this import. With the parent reported absent, the finder
    serves it from the application, and the same import is refused."""
    remove = (
        ""
        if operator_parent_kept
        else (
            "import lionagi._moved as moved\n"
            "on_disk = moved.still_on_disk\n"
            "moved.still_on_disk = lambda name: name != 'lionagi.studio.operator' and on_disk(name)\n"
        )
    )
    out = _run_fresh(
        _BLOCK_THE_APPLICATION + remove + "import warnings\n"
        "with warnings.catch_warnings(record=True) as caught:\n"
        "    warnings.simplefilter('always')\n"
        "    try:\n"
        "        import lionagi.studio.operator.redact as redact\n"
        "    except ImportError as exc:\n"
        "        print('refused', exc.name)\n"
        "    else:\n"
        "        print(redact.__name__)\n"
        "print(len([w for w in caught if issubclass(w.category, DeprecationWarning)]))\n"
        "print(sorted(m for m in sys.modules if m.partition('.')[0] == 'lionagi_studio'))\n"
    )
    lines = out.strip().splitlines()
    if operator_parent_kept:
        assert lines == ["lionhub.serve.daemon.services.redact", "1", "[]"], out
    else:
        assert lines[0] == "refused lionagi_studio", out


def test_the_operator_parent_forwards_its_three_names_with_one_warning():
    """One moved package, one warning, pointed at the line that read the names."""
    out = _run_fresh(
        "import sys, warnings\n"
        "import lionagi.studio.operator as old\n"
        "print(sorted(m for m in sys.modules if m.partition('.')[0] == 'lionagi_studio'))\n"
        "with warnings.catch_warnings(record=True) as caught:\n"
        "    warnings.simplefilter('always')\n"
        "    from lionagi.studio.operator import (\n"
        "        OperatorCoordinator,\n"
        "        get_operator_coordinator,\n"
        "        reset_operator_coordinator_for_testing,\n"
        "    )\n"
        "    old.OperatorCoordinator\n"
        "import lionagi_studio.operator as new\n"
        "print(\n"
        "    OperatorCoordinator is new.OperatorCoordinator\n"
        "    and get_operator_coordinator is new.get_operator_coordinator\n"
        "    and reset_operator_coordinator_for_testing is new.reset_operator_coordinator_for_testing\n"
        ")\n"
        "moved = [w for w in caught if issubclass(w.category, DeprecationWarning)]\n"
        "print(len(moved))\n"
        "print(moved[0].message)\n"
        "print(moved[0].filename, moved[0].lineno)\n"
        "try:\n"
        "    old.not_a_moved_name\n"
        "except AttributeError:\n"
        "    print('AttributeError')\n"
    )
    assert out.strip().splitlines() == [
        "[]",
        "True",
        "1",
        "lionagi.studio.operator moved to lionagi_studio.operator; the old import path is "
        "removed in lionagi 2.0.0. Import from lionagi_studio.operator instead. "
        f"{_moved.HUB_STAYS}",
        "<string> 6",
        "AttributeError",
    ], out


def test_a_forwarded_name_without_the_application_raises_without_a_warning():
    """The application is imported before the warning, so a reader of an old name whose
    application is not installed gets the import error and no word of where it moved."""
    out = _run_fresh(
        _BLOCK_THE_APPLICATION + "import warnings\n"
        "import lionagi.studio.operator as old\n"
        "with warnings.catch_warnings(record=True) as caught:\n"
        "    warnings.simplefilter('always')\n"
        "    try:\n"
        "        old.OperatorCoordinator\n"
        "    except ImportError as exc:\n"
        "        print('refused', exc.name)\n"
        "print(len([w for w in caught if issubclass(w.category, DeprecationWarning)]))\n"
    )
    assert out.strip().splitlines() == ["refused lionagi_studio", "0"], out


_BLOCK_THE_HUB = (
    "import importlib.abc, sys\n"
    "class _Block(importlib.abc.MetaPathFinder):\n"
    "    def find_spec(self, fullname, path=None, target=None):\n"
    "        if fullname == 'lionhub' or fullname.startswith('lionhub.'):\n"
    "            raise ModuleNotFoundError(f'No module named {fullname!r}', name=fullname)\n"
    "        return None\n"
    "sys.meta_path.insert(0, _Block())\n"
)


def test_the_old_registration_path_without_the_hub_fails_as_every_hub_row_does():
    """With lionhub absent, ``lionagi._auto`` raises what each other old name served from the
    hub raises: the missing-package error for lionhub, the same type, name and message."""
    olds = [
        row.old
        for row in _moved.MOVED
        if row.new.split(".")[0] == "lionhub" and not _moved.still_on_disk(row.old)
    ]
    assert "lionagi._auto" in olds
    assert len(olds) > 1
    out = _run_fresh(
        _BLOCK_THE_HUB + "import importlib, json\n"
        f"olds = {olds!r}\n"
        "seen = {}\n"
        "for old in olds:\n"
        "    try:\n"
        "        importlib.import_module(old)\n"
        "    except ModuleNotFoundError as exc:\n"
        "        seen[old] = [type(exc).__name__, exc.name, str(exc)]\n"
        "    else:\n"
        "        seen[old] = 'imported'\n"
        "print(json.dumps(seen))\n"
    )
    seen = json.loads(out)
    expected = ["ModuleNotFoundError", "lionhub", "No module named 'lionhub'"]
    assert seen["lionagi._auto"] == expected, seen["lionagi._auto"]
    assert {old: answer for old, answer in seen.items() if answer != expected} == {}


def test_each_kept_parent_is_the_parent_of_a_module_moved_to_the_hub():
    for name in KEPT_PARENTS:
        children = [
            row.old
            for row in _moved.MOVED
            if row.old.startswith(name + ".") and not row.new.startswith("lionagi_studio")
        ]
        assert children, f"{name} is kept but no hub row needs it as a parent"


def test_a_kept_parent_imports_as_itself_and_its_children_still_move():
    for name in sorted(KEPT_PARENTS):
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            module = importlib.import_module(name)
        assert module.__name__ == name
        assert module.__file__.startswith(str(SOURCE_ROOTS[0]))
        assert not [w for w in caught if issubclass(w.category, DeprecationWarning)]
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        for old, new in (
            ("lionagi.studio.app", "lionagi_studio.app"),
            ("lionagi.studio.services.agents", "lionagi_studio.services.agents"),
            ("lionagi.studio.services.runs", "lionhub.serve.daemon.services.runs"),
        ):
            assert importlib.import_module(old) is importlib.import_module(new), old


def test_finder_steps_aside_for_a_module_still_at_its_old_path(tmp_path, monkeypatch):
    old = _moved.MOVED[0].old
    submodule = next(name for name, _ in PAIRS if name.startswith(old + "."))
    package = tmp_path.joinpath(*old.split(".")[1:])
    package.mkdir(parents=True)
    finder = next(f for f in sys.meta_path if getattr(f, "lionagi_moved", False))
    monkeypatch.setattr(_moved, "_LIONAGI_DIR", str(tmp_path))
    assert finder.find_spec(old) is not None
    (package / "__init__.py").write_text("")
    assert _moved.still_on_disk(old)
    assert finder.find_spec(old) is None
    assert finder.find_spec(submodule) is not None


@pytest.mark.parametrize("row", _moved.MOVED, ids=[row.old for row in _moved.MOVED])
def test_removal_release_is_ahead_of_this_version(row):
    # Fails on the release that reaches ``removed_in``: delete the row and its old
    # callers' last chance is over, as the CHANGELOG said it would be.
    assert _release(row.deprecated_in) < _release(row.removed_in)
    assert _release(__version__) < _release(row.removed_in), (
        f"{row.old} was due for removal in {row.removed_in}; delete its row"
    )


def _module_of(path: Path) -> str | None:
    root = next((r for r in SOURCE_ROOTS if path.is_relative_to(r)), None)
    if root is None:
        return None
    parts = [root.name, *path.relative_to(root).with_suffix("").parts]
    return ".".join(parts[:-1] if parts[-1] == "__init__" else parts)


_RETAINED_DEPRECATION_MESSAGES = {
    "lionhub.orchestration.runs": {
        "lionagi.cli._runs.teardown_orchestration_persist is deprecated; "
        "use lionhub.orchestration.runs.teardown_persist instead."
    }
}


def _old_references(path: Path, source: str | None = None) -> list[str]:
    if source is None:
        source = path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(path))
    scanner = Scanner(_module_of(path) or "", path, set(), {})
    scanner.visit(tree)
    # The shared scanner resolves dynamic imports, including aliases and relative names.
    dynamic = {
        (line, target)
        for _, target, line, kind in scanner.edges
        if kind == "dynamic_literal" and _moved.resolve(target) is not None
    }
    found = []
    for node in ast.walk(tree):
        names: list[str] = []
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            base = scanner.resolve("." * node.level + (node.module or ""))
            if base:
                names = [base, *(f"{base}.{alias.name}" for alias in node.names)]
        elif isinstance(node, ast.Call):
            func = node.func
            callee = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
            names = [
                arg.value
                for arg in node.args
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str)
            ]
            # A moved module keeps the logger name it had before the move, so logging
            # configuration keyed on that name still applies. Only its own old name or an
            # old package containing it; any other old name is a reference.
            if callee == "getLogger":
                own = _module_of(path)
                names = [
                    name
                    for name in names
                    if not (
                        (
                            path == ROOT / "lionagi/protocols/action/gate.py"
                            and name == "lionagi.agent.gate"
                        )
                        # The admin helpers were extracted into scheduler liveness.
                        or (
                            own == "lionhub.orchestration.scheduler.liveness"
                            and name == "lionagi.studio.services.admin"
                        )
                        # Schedule timing was extracted from the Studio config module.
                        or (
                            own == "lionhub.orchestration.schedule.timing"
                            and name == "lionagi.studio.config"
                        )
                        or name.startswith("lionagi.studio.scheduler.")
                        or name == "lionagi.studio.scheduler"
                        or name.startswith("lionagi.studio.services.scheduler_state")
                        # The CLI's logger names stay as they were (D5): its channel loggers,
                        # the package logger other modules log through, and the names its
                        # modules had before the move. A module moved by a row of its own
                        # keeps only its own old name, as above.
                        or ((row := _moved._row(name)) is not None and row.old == "lionagi.cli")
                        or (
                            own
                            and (new := _moved.resolve(name))
                            and (own == new or own.startswith(new + "."))
                        )
                    )
                ]
            # The original deprecation text names its old callable without importing it.
            if (
                isinstance(func, ast.Attribute)
                and isinstance(func.value, ast.Name)
                and func.value.id == "warnings"
                and func.attr == "warn"
                and len(node.args) >= 2
                and isinstance(node.args[1], ast.Name)
                and node.args[1].id == "DeprecationWarning"
            ):
                retained = _RETAINED_DEPRECATION_MESSAGES.get(_module_of(path), set())
                names = [
                    arg.value
                    for index, arg in enumerate(node.args)
                    if isinstance(arg, ast.Constant)
                    and isinstance(arg.value, str)
                    and not (index == 0 and arg.value in retained)
                ]
        # Positional strings can be old references even on a non-import call.
        # Emit each as before, removing any import edge it already accounts for.
        for name in names:
            if _moved.resolve(name) is not None:
                found.append(f"{path.relative_to(ROOT)}:{node.lineno}: {name}")
                dynamic.discard((node.lineno, name))
    found.extend(f"{path.relative_to(ROOT)}:{line}: {name}" for line, name in sorted(dynamic))
    return found


def test_reference_check_preserves_only_the_original_own_deprecation_text():
    path = SOURCE_ROOTS[1] / "orchestration" / "runs.py"
    other = path.with_name("_probe.py")
    message = (
        "lionagi.cli._runs.teardown_orchestration_persist is deprecated; "
        "use lionhub.orchestration.runs.teardown_persist instead."
    )
    warning = f"warnings.warn({message!r}, DeprecationWarning)\n"
    changed_message = message + " "
    assert _old_references(path, warning) == []
    assert _old_references(other, warning)
    for source in (
        f"warnings.warn({message!r}, RuntimeWarning)\n",
        f"other.warn({message!r}, DeprecationWarning)\n",
        f"warnings.warn({changed_message!r}, DeprecationWarning)\n",
        f"importlib.import_module({message!r})\n",
        f"warnings.warn('safe', DeprecationWarning, {message!r})\n",
    ):
        assert _old_references(path, source), source
    repeated = f"warnings.warn({message!r}, DeprecationWarning, {message!r})\n"
    assert len(_old_references(path, repeated)) == 1
    imports = "import lionagi.cli._runs\nimportlib.import_module('lionagi.cli._runs')\n"
    assert len(_old_references(path, warning + imports)) == 2


def test_no_source_file_imports_an_old_name():
    files = [p for root in SOURCE_ROOTS for p in root.rglob("*.py")]
    assert any(p.name == "_moved.py" for p in files)
    assert any(p.is_relative_to(SOURCE_ROOTS[1]) for p in files)
    assert any(p.is_relative_to(APP_ROOT) for p in files)
    offenders = [hit for p in files if p.name != "_moved.py" for hit in _old_references(p)]
    assert offenders == []


def test_the_reference_check_sees_each_form_of_old_reference():
    old = _moved.MOVED[0].old
    leaf = old.rpartition(".")[2]
    probe = ROOT / "lionagi" / "cli" / "_probe.py"
    source = (
        f"import {old}\n"
        f"from {old} import x\n"
        f"from ..{leaf} import y\n"
        f"importlib.import_module({old!r})\n"
        f"logging.getLogger({old!r})\n"
    )
    hits = _old_references(probe, source)
    assert [int(hit.split(":")[1]) for hit in hits] == [1, 2, 2, 3, 3, 4, 5], hits


@pytest.mark.parametrize(
    "call",
    [
        "importlib.import_module(name={old!r})",
        "__import__(name={old!r})",
        "from builtins import __import__ as load\nload(name={old!r})",
        "import importlib as lib\nlib.import_module(name={relative!r}, package={parent!r})",
        "from importlib import import_module as load\nload(name={old!r})",
        "lionagi.ln.import_module(package_name={parent!r}, module_name={leaf!r})",
        "lionagi.ln.import_module(package_name={old!r})",
        "from lionagi.ln import import_module as load\nload(package_name={old!r})",
    ],
)
def test_old_reference_check_reads_the_dynamic_import_module_keyword(call):
    probe = SOURCE_ROOTS[0] / "test_probe.py"
    old = _moved.MOVED[0].old
    parent, _, leaf = old.rpartition(".")
    source = call.format(old=old, relative="." + leaf, parent=parent, leaf=leaf)
    source += (
        "\nfrom other import import_module as load\n"
        f"load(name={old!r})\nother(package_name={old!r})\n"
    )
    hits = _old_references(probe, source)
    assert hits == [f"{probe.relative_to(ROOT)}:{len(call.splitlines())}: {old}"]


def test_a_moved_module_may_keep_only_its_own_old_logger_name():
    row = _moved.MOVED[0]
    inside = ROOT / "lionhub" / "src" / Path(*row.new.split(".")) / "_probe.py"
    source = (
        f"logging.getLogger({row.old!r})\n"
        f"logging.getLogger({row.old + '._probe'!r})\n"
        f"logging.getLogger({row.old + '._other'!r})\n"
    )
    hits = _old_references(inside, source)
    assert [int(hit.split(":")[1]) for hit in hits] == [3], hits
    other_core = ROOT / "lionagi" / "protocols" / "action" / "tool.py"
    claimed = _old_references(other_core, 'logging.getLogger("lionagi.agent.hooks")')
    assert len(claimed) == 1, claimed
    liveness = SOURCE_ROOTS[1] / "orchestration/scheduler/liveness.py"
    admin = "lionagi.studio.services.admin"
    assert _old_references(liveness, f"logging.getLogger({admin!r})") == []
    assert _old_references(liveness, f"import {admin}")
    assert _old_references(liveness.with_name("_probe.py"), f"logging.getLogger({admin!r})")


# The core packages under lionagi/ that name a lionhub module: they hold a listed
# interim edge into the hub (see test_provider_interim_edge_inventory). Every other
# package never names lionhub. The set must match what the tree does, and it shrinks as
# each interim edge is removed, so a package that stops naming lionhub is removed from it
# too. The Studio application, which imports the hub, now lives outside lionagi/. The
# protocols edge is the async PostgreSQL adapter hook (test_the_protocols_interim_edge_
# is_only_the_postgres_adapter_hook).
LIONHUB_USERS_UNDER_LIONAGI = frozenset({"protocols", "service"})

_LIONHUB_NAME = re.compile(r"lionhub(\.[A-Za-z_][A-Za-z0-9_]*)*")


def _module_names(pattern: re.Pattern[str], path: Path, source: str | None = None) -> list[str]:
    """Find imports and string literals naming modules that match the package pattern."""
    text = path.read_text(encoding="utf-8") if source is None else source
    tree = ast.parse(text, filename=str(path))
    hits = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            names = [node.module or ""]
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            names = [node.value]
        else:
            continue
        hits += [f"{path}:{node.lineno}: {n}" for n in names if pattern.fullmatch(n)]
    return hits


def test_only_packages_with_listed_interim_edges_name_lionhub():
    lionagi = SOURCE_ROOTS[0]
    users = {}
    # _moved.py names lionhub as data: the table of new paths it serves old names from.
    for path in lionagi.rglob("*.py"):
        if path.name != "_moved.py" and _module_names(_LIONHUB_NAME, path):
            top = path.relative_to(lionagi).parts[0]
            users.setdefault(top.removesuffix(".py"), []).append(str(path.relative_to(ROOT)))
    assert set(users) == LIONHUB_USERS_UNDER_LIONAGI, users


def test_the_protocols_interim_edge_is_only_the_postgres_adapter_hook():
    """Under ``lionagi/protocols`` the hub is named only inside ``_ensure_postgres_adapter``:
    the import of the adapter module, and the name it compares a missing module against."""
    protocols = SOURCE_ROOTS[0] / "protocols"
    node = protocols / "graph" / "node.py"
    hits = {
        path: names
        for path in protocols.rglob("*.py")
        if (names := _module_names(_LIONHUB_NAME, path))
    }
    assert set(hits) == {node}, hits
    tree = ast.parse(node.read_text(encoding="utf-8"), filename=str(node))
    (hook,) = [
        fn
        for fn in tree.body
        if isinstance(fn, ast.FunctionDef) and fn.name == "_ensure_postgres_adapter"
    ]
    lines = range(hook.lineno, hook.end_lineno + 1)
    named = []
    for hit in hits[node]:
        _, line, name = hit.rsplit(":", 2)
        assert int(line) in lines, hit
        named.append(name.strip())
    assert sorted(named) == ["lionhub", "lionhub.integrations.postgres_adapter"], named


def test_the_lionhub_check_sees_each_form_of_reference():
    probe = ROOT / "lionagi" / "cli" / "_probe.py"
    source = (
        "import lionhub.orchestration\n"
        "from lionhub.orchestration import patterns\n"
        "importlib.import_module('lionhub.orchestration.patterns')\n"
        "PREFIXES = ('lionhub.', 'lionhubx.orchestration')\n"
    )
    hits = _module_names(_LIONHUB_NAME, probe, source)
    assert [int(hit.split(":")[1]) for hit in hits] == [1, 2, 3], hits


_STUDIO_NAME = re.compile(r"lionagi_studio(\.[A-Za-z_][A-Za-z0-9_]*)*")


def test_the_core_names_no_studio_backend_module():
    # The Studio application lives in apps/studio/backend and imports the core; the core
    # never imports it back. _moved.py names it as data: the table that serves the old
    # lionagi.studio path from it until 2.0.0.
    lionagi = SOURCE_ROOTS[0]
    paths = sorted(lionagi.rglob("*.py"))
    assert len(paths) > 100, "the core tree was not found, so this checks nothing"
    hits = [
        hit
        for path in paths
        if path.name != "_moved.py"
        for hit in _module_names(_STUDIO_NAME, path)
    ]
    assert hits == []
    assert _module_names(_STUDIO_NAME, lionagi / "_moved.py"), "_moved.py names no Studio module"


def test_the_studio_check_sees_each_form_of_reference():
    probe = ROOT / "lionagi" / "hooks" / "_probe.py"
    source = (
        "import lionagi_studio.operator\n"
        "from lionagi_studio.operator import store\n"
        "importlib.import_module('lionagi_studio.services.agents')\n"
        "PREFIXES = ('lionagi_studio.', 'lionagi_studiox.app')\n"
    )
    hits = _module_names(_STUDIO_NAME, probe, source)
    assert [int(hit.split(":")[1]) for hit in hits] == [1, 2, 3], hits


# The state store's database packages. The store moved into lionhub, so no module under
# lionagi/ imports them, and the core can drop them from its dependencies when lionhub
# becomes its own distribution. The one string allowed is the name the postgres
# availability check hands to ``is_import_installed``, which loads nothing.
_STORE_DEPENDENCY = re.compile(r"(sqlalchemy|aiosqlite)(\.[A-Za-z_][A-Za-z0-9_]*)*")
_STORE_DEPENDENCY_NAMED_IN_THE_CORE = {"lionagi/adapters/_utils.py": ["sqlalchemy"]}


def test_the_core_imports_none_of_the_state_store_s_database_packages():
    lionagi = SOURCE_ROOTS[0]
    paths = sorted(lionagi.rglob("*.py"))
    assert len(paths) > 100, "the core tree was not found, so this checks nothing"
    named = {}
    for path in paths:
        if hits := _module_names(_STORE_DEPENDENCY, path):
            named[path.relative_to(ROOT).as_posix()] = [hit.rsplit(": ", 1)[1] for hit in hits]
    assert named == _STORE_DEPENDENCY_NAMED_IN_THE_CORE, named
    engine = SOURCE_ROOTS[1] / "state" / "engine.py"
    store = {
        hit.rsplit(": ", 1)[1].split(".")[0] for hit in _module_names(_STORE_DEPENDENCY, engine)
    }
    assert store == {"aiosqlite", "sqlalchemy"}, "the state store does not name both packages"


# The hub's provider modules, as dotted names. A reference is an import, a from-import or a
# string that is exactly one such name: ``lionhub.providersx`` is another package, and a
# prefix such as ``lionhub.providers.`` names no module.
_HUB_PROVIDER = re.compile(r"lionhub\.providers(\.[A-Za-z_][A-Za-z0-9_]*)*")


def _provider_references(path: Path, source: str | None = None) -> list[tuple[str, int, str]]:
    """Every reference in ``path`` to a ``lionhub.providers`` module: ``(module, line, scope)``.

    ``scope`` is ``"function"`` for a reference in the body of a ``def``, ``async def`` or
    ``lambda``, and ``"module"`` for any other: the body of a class, a decorator and a default
    value all run when the module is imported. An import under ``if TYPE_CHECKING:`` is at
    module scope too, because this reads the source and does not run it. A from-import names
    the module it imports from, so ``from lionhub.providers.openai import codex`` refers to
    ``lionhub.providers.openai`` and ``from lionhub import providers`` to ``lionhub.providers``.
    """
    text = path.read_text(encoding="utf-8") if source is None else source
    resolver = Scanner(_module_of(path) or "", path, set(), {})
    hits: list[tuple[str, int, str]] = []
    pending: list[tuple[ast.AST, str]] = [(ast.parse(text, filename=str(path)), "module")]
    while pending:
        node, scope = pending.pop()
        names: list[str] = []
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            base = resolver.resolve("." * node.level + (node.module or ""))
            if base and _HUB_PROVIDER.fullmatch(base):
                names = [base]
            elif base:
                names = [f"{base}.{alias.name}" for alias in node.names]
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            names = [node.value]
        hits += [(name, node.lineno, scope) for name in names if _HUB_PROVIDER.fullmatch(name)]
        body: list = []
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            body = node.body
        elif isinstance(node, ast.Lambda):
            body = [node.body]
        pending += [
            (child, "function" if child in body else scope) for child in ast.iter_child_nodes(node)
        ]
    return sorted(hits, key=lambda hit: (hit[1], hit[0]))


def _provider_inventory() -> dict[str, list[str]]:
    """The hub provider modules each file under lionagi/ refers to, one name per reference."""
    lionagi = SOURCE_ROOTS[0]
    found = {}
    # _moved.py names lionhub as data: the table of new paths it serves old names from.
    for path in sorted(lionagi.rglob("*.py")):
        if path.name == "_moved.py":
            continue
        modules = sorted(module for module, _, _ in _provider_references(path))
        if modules:
            found[path.relative_to(lionagi).as_posix()] = modules
    return found


# Every reference lionagi still holds to a lionhub provider module, by file (relative to
# lionagi/) and target module, one entry per reference. Each is a listed interim edge: this
# table changes when an edge is removed or a new one is added, never as a side effect.
PROVIDER_INTERIM_EDGES = {
    # Every import here is inside a function (see the test of that below).
    "service/connections/_provider_compat.py": [
        # ``_MANIFEST_MODULE`` loads the default provider catalog on its first use.
        "lionhub.providers.manifest",
    ],
}


def test_provider_interim_edge_inventory():
    expected = {path: sorted(names) for path, names in PROVIDER_INTERIM_EDGES.items()}
    assert _provider_inventory() == expected


def test_the_studio_engine_does_not_use_the_provider_compatibility_module():
    # Studio reads the codex effort default from the hub itself; the compatibility module is
    # the core's automatic provider source and nothing an application calls.
    source = (APP_ROOT / "operator" / "engine.py").read_text(encoding="utf-8")
    assert "lionhub.serve.daemon.services.redact" in source, "the engine file was not read"
    assert "codex_unset_effort_from_config" in source
    assert "_provider_compat" not in source


def test_the_agent_factory_imports_the_hub_providers_only_inside_functions():
    hits = _provider_references(SOURCE_ROOTS[1] / "agent" / "factory.py")
    assert hits, "lionhub/agent/factory.py names no hub provider module, so this checks nothing"
    assert [hit for hit in hits if hit[2] == "module"] == []


def test_the_provider_check_sees_each_form_of_reference():
    # A relative import resolves only inside lionagi or lionhub, so the probe sits in the hub.
    probe = ROOT / "lionhub" / "src" / "lionhub" / "orchestration" / "_probe.py"
    source = (
        "import lionhub.providers.openai.chat\n"
        "from lionhub.providers.google.gemini_code import resolve\n"
        "from lionhub import providers\n"
        "from ..providers.anthropic import messages\n"
        "NAMES = ['lionhub.providers.groq.chat']\n"
        "BY_KEY = {'pi': 'lionhub.providers.pi.cli'}\n"
        "def lazy():\n"
        "    import lionhub.providers.exa.search\n"
        "if TYPE_CHECKING:\n"
        "    from lionhub.providers.ollama.chat import Endpoint\n"
        "async def later():\n"
        "    from lionhub.providers.nvidia_nim.chat import Endpoint\n"
        "def with_default(path='lionhub.providers.lattice.chat'):\n"
        "    return path\n"
        "import lionhub.providersx\n"
        "PREFIX = 'lionhub.providers.'\n"
        "import lionhub.orchestration\n"
        "OTHER = 'lionhub.orchestration.patterns'\n"
    )
    assert _provider_references(probe, source) == [
        ("lionhub.providers.openai.chat", 1, "module"),
        ("lionhub.providers.google.gemini_code", 2, "module"),
        ("lionhub.providers", 3, "module"),
        ("lionhub.providers.anthropic", 4, "module"),
        ("lionhub.providers.groq.chat", 5, "module"),
        ("lionhub.providers.pi.cli", 6, "module"),
        ("lionhub.providers.exa.search", 8, "function"),
        ("lionhub.providers.ollama.chat", 10, "module"),
        ("lionhub.providers.nvidia_nim.chat", 12, "function"),
        ("lionhub.providers.lattice.chat", 13, "module"),
    ]


# Every provider key the endpoint registry accepts: a provider name or one of its aliases.
PROVIDER_KEYS = (
    "ag2",
    "anthropic",
    "autogen",
    "claude",
    "claude-code",
    "claude_code",
    "codex",
    "deepseek",
    "exa",
    "firecrawl",
    "gemini",
    "gemini-api",
    "gemini-cli",
    "gemini-code",
    "gemini_cli",
    "gemini_code",
    "groq",
    "lattice",
    "nim",
    "nvidia",
    "nvidia_nim",
    "ollama",
    "open-router",
    "openai",
    "openai-codex",
    "openrouter",
    "perplexity",
    "pi",
    "pi-code",
    "pi_code",
    "scripted",
    "tavily",
)


def _isolated_environment(home: Path) -> dict[str, str]:
    """The environment of a child interpreter whose home and config directories are ``home``."""
    import os

    return {
        **os.environ,
        "HOME": str(home),
        "USERPROFILE": str(home),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "XDG_DATA_HOME": str(home / ".local" / "share"),
        "XDG_CACHE_HOME": str(home / ".cache"),
        "CODEX_HOME": str(home / ".codex"),
    }


def test_the_provider_keys_are_the_keys_the_registry_accepts(tmp_path):
    out = _run_fresh(
        "from lionagi.service.connections.registry import EndpointRegistry\n"
        "EndpointRegistry.list_providers()\n"
        "print(sorted(EndpointRegistry._alias_owners))\n",
        env=_isolated_environment(tmp_path),
    )
    assert ast.literal_eval(out.strip().splitlines()[-1]) == sorted(PROVIDER_KEYS)


# A key builds its endpoint from the hub, or is the core scripted provider. The model name
# and key are placeholders: nothing is called, the iModel is only constructed. exa, firecrawl
# and tavily offer several endpoints, so each key is built with the first one registered for
# its provider; without one they build the generic core endpoint.
_PROVIDER_PROBE = (
    "import sys\n"
    "import lionagi\n"
    "loaded = [m for m in sys.modules if m == 'lionhub' or m.startswith('lionhub.')]\n"
    "assert not loaded, loaded\n"
    "from lionagi.service.connections.registry import EndpointRegistry\n"
    "from lionagi.service.imodel import iModel\n"
    "key = {key!r}\n"
    "owner = EndpointRegistry.canonical_provider(key)\n"
    "endpoint = next(\n"
    "    e['endpoint'] for e in EndpointRegistry.list_providers() if e['provider'] == owner\n"
    ")\n"
    "try:\n"
    "    model = iModel(provider=key, model='placeholder-model', api_key='x', endpoint=endpoint)\n"
    "except ModuleNotFoundError as exc:\n"
    "    if (exc.name or '').split('.')[0] in ('lionagi', 'lionhub'):\n"
    "        raise\n"
    "    print('SKIP', exc.name)\n"
    "    raise SystemExit(0)\n"
    "print('MODULE', type(model.endpoint).__module__)\n"
)


@pytest.mark.parametrize("key", PROVIDER_KEYS)
def test_a_provider_key_builds_its_endpoint_in_a_fresh_interpreter(key, tmp_path):
    out = _run_fresh(_PROVIDER_PROBE.format(key=key), env=_isolated_environment(tmp_path))
    probed = out.strip().splitlines()[-1].split()
    if probed[0] == "SKIP":
        reason = f"{key}: optional dependency {probed[1]} is not installed"
        print(reason)
        pytest.skip(reason)
    assert probed[0] == "MODULE", out
    module = probed[1]
    assert module.startswith("lionhub.providers.") or module == "lionagi.testing._endpoint", (
        f"{key} built its endpoint from {module}"
    )


# Wave 2 moves these out of the core (D6), so the rest of lionagi must not import them. Logger
# names such as "lionagi.cli.warn" are strings, not imports, and D5 keeps them.
WAVE_2 = ("cli", "mcp", "studio")
_WAVE_2_NAME = re.compile(rf"lionagi\.({'|'.join(WAVE_2)})(\.[A-Za-z_][A-Za-z0-9_]*)*")
_IMPORT_CALLS = frozenset({"import_module", "__import__"})


def _call_argument(node: ast.Call, position: int, keyword: str) -> ast.expr | None:
    if len(node.args) > position:
        return node.args[position]
    return next((kw.value for kw in node.keywords if kw.arg == keyword), None)


def _literal_import_name(node: ast.Call, call: str, package: tuple[str, ...]) -> str | None:
    """The module a literal ``import_module``/``__import__`` call names, resolved like importlib."""
    name = _call_argument(node, 0, "name")
    if not (isinstance(name, ast.Constant) and isinstance(name.value, str)):
        return None
    if not name.value.startswith("."):
        return name.value
    if call != "import_module":
        # ``__import__`` takes ``globals`` second and its level as an argument of its own.
        return None
    # A relative name resolves against the ``package`` argument; ``__package__`` is this module's.
    anchor = _call_argument(node, 1, "package")
    if isinstance(anchor, ast.Constant) and isinstance(anchor.value, str):
        parts = tuple(anchor.value.split("."))
    elif isinstance(anchor, ast.Name) and anchor.id == "__package__":
        parts = package
    else:
        return None
    level = len(name.value) - len(name.value.lstrip("."))
    return ".".join((*parts[: len(parts) - level + 1], *filter(None, [name.value[level:]])))


def _wave_2_imports(path: Path, source: str | None = None) -> list[str]:
    """Every import of a wave-2 package in ``path``: absolute, relative, or a literal dynamic one."""
    text = path.read_text(encoding="utf-8") if source is None else source
    package = path.relative_to(ROOT).with_suffix("").parts[:-1]
    tree = ast.parse(text, filename=str(path))
    # ``from importlib import import_module as load`` makes ``load(...)`` an import call too.
    calls = {name: name for name in _IMPORT_CALLS} | {
        alias.asname: alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module == "importlib"
        for alias in node.names
        if alias.name in _IMPORT_CALLS and alias.asname
    }
    hits = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            base = package[: len(package) - node.level + 1] if node.level else ()
            module = ".".join((*base, *filter(None, [node.module])))
            names = [module, *(f"{module}.{alias.name}" for alias in node.names)]
        elif (
            isinstance(node, ast.Call)
            and getattr(node.func, "attr", getattr(node.func, "id", None)) in calls
        ):
            call = calls[getattr(node.func, "attr", getattr(node.func, "id", None))]
            names = [n for n in [_literal_import_name(node, call, package)] if n]
        else:
            continue
        hits += [f"{path}:{node.lineno}: {n}" for n in names if _WAVE_2_NAME.fullmatch(n)][:1]
    return hits


def test_the_core_imports_no_package_that_moves_in_wave_2():
    lionagi = SOURCE_ROOTS[0]
    hits = [
        hit
        for path in sorted(lionagi.rglob("*.py"))
        if path.relative_to(lionagi).parts[0] not in WAVE_2
        for hit in _wave_2_imports(path)
    ]
    assert hits == [], hits


def test_the_wave_2_check_sees_each_form_of_import():
    probe = ROOT / "lionagi" / "hooks" / "_probe.py"
    source = (
        "from lionagi.cli._runs import RunDir\n"
        "from ..mcp import server\n"
        "importlib.import_module('lionagi.studio.app')\n"
        "import lionagi.cli\n"
        "from lionagi import studio\n"
        "from .. import cli\n"
        "importlib.import_module(name='lionagi.mcp')\n"
        "importlib.import_module('.cli._runs', package='lionagi')\n"
        "importlib.import_module('..studio', __package__)\n"
        "from importlib import import_module as load\n"
        "load('lionagi.cli')\n"
        "WARN = 'lionagi.cli.warn'\n"
        "from lionagi.client import x\n"
        "from . import cli\n"
        "importlib.import_module('.client', package='lionagi')\n"
        "__import__('.cli', globals())\n"
        "importlib.import_module(name=module_name)\n"
    )
    hits = _wave_2_imports(probe, source)
    assert sorted(int(hit.split(":")[1]) for hit in hits) == [1, 2, 3, 4, 5, 6, 7, 8, 9, 11], hits


def test_the_frame_walk_skips_the_root_lazy_export_frames_and_nothing_else_in_their_files():
    import lionagi
    from lionagi.ln import _lazy_init

    # A root lazy export reaches a moved module through these two frames.
    assert _moved._is_import_machinery(lionagi.__getattr__.__code__)
    assert _moved._is_import_machinery(_lazy_init.lazy_import.__code__)
    # Other code in the same files is still the caller's code.
    assert not _moved._is_import_machinery(_lazy_init.LazyInit.ensure.__code__)
    assert not _moved._is_import_machinery(
        test_the_frame_walk_skips_the_root_lazy_export_frames_and_nothing_else_in_their_files.__code__
    )


_ROOT_LNDL_EXPORTS = (
    "InvalidConstructorError",
    "LNDLError",
    "LNDLOutput",
    "MissingFieldError",
    "MissingLvarError",
    "TypeMismatchError",
    "extract_lndl_blocks",
    "get_lndl_system_prompt",
    "normalize_lndl_text",
)

# The line that first reads a root LNDL export is line 6 of this program.
_ROOT_LNDL_ACCESS = """\
import importlib, json, sys, warnings
import lionagi
before = sorted(n for n in sys.modules if n == "lionhub" or n.startswith("lionhub."))
with warnings.catch_warnings(record=True) as caught:
    warnings.simplefilter("always")
    first = lionagi.LNDLOutput
    rest = {name: getattr(lionagi, name) for name in sys.argv[1:]}
hub = importlib.import_module("lionhub.lndl")
print(json.dumps({
    "before": before,
    "same": {name: rest[name] is getattr(hub, name) for name in rest},
    "first_same": first is hub.LNDLOutput,
    "warnings": [
        [w.category.__name__, w.filename, w.lineno, str(w.message)] for w in caught
    ],
}))
"""


def test_a_root_lndl_export_is_the_moved_object_and_warns_at_the_callers_line():
    proc = subprocess.run(  # noqa: S603 -- this interpreter, a fixed program
        [sys.executable, "-c", _ROOT_LNDL_ACCESS, *_ROOT_LNDL_EXPORTS],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc.returncode == 0, proc.stdout[-2000:] + proc.stderr[-2000:]
    result = json.loads(proc.stdout)
    assert result["before"] == []
    assert result["first_same"] is True
    assert result["same"] == dict.fromkeys(_ROOT_LNDL_EXPORTS, True)
    moved = [w for w in result["warnings"] if "lionhub.lndl" in w[3]]
    # Each root name warns once, by its own name: the first read on line 6, the rest on line 7.
    # LNDLOutput is read again on line 7 and does not warn twice.
    assert [(w[0], w[1], w[2]) for w in moved] == [("DeprecationWarning", "<string>", 6)] + [
        ("DeprecationWarning", "<string>", 7)
    ] * (len(_ROOT_LNDL_EXPORTS) - 1), result
    assert [w[3].split(" ", 1)[0] for w in moved] == ["lionagi.LNDLOutput"] + [
        f"lionagi.{name}" for name in _ROOT_LNDL_EXPORTS if name != "LNDLOutput"
    ], result


# Every lionhub.lndl module a file under lionagi/ names, by file (relative to lionagi/). The CLI's
# API leg built the LNDL Middle lazily until the CLI moved to the hub; no file under lionagi/
# names the language now.
LNDL_INTERIM_EDGES: dict[str, list[str]] = {}

_HUB_LNDL = re.compile(r"lionhub\.lndl(\.[A-Za-z_][A-Za-z0-9_]*)*")


def test_lndl_interim_edge_inventory():
    lionagi = SOURCE_ROOTS[0]
    found = {}
    # _moved.py names lionhub as data: the table of new paths it serves old names from.
    for path in sorted(lionagi.rglob("*.py")):
        if path.name == "_moved.py":
            continue
        names = sorted(
            name
            for name in (hit.rsplit(": ", 1)[1] for hit in _module_names(_LIONHUB_NAME, path))
            if _HUB_LNDL.fullmatch(name)
        )
        if names:
            found[path.relative_to(lionagi).as_posix()] = names
    assert found == LNDL_INTERIM_EDGES
