# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Hook admission and class fallback retain their module-loading behavior."""

import importlib
import sys
import types

import pytest

import lionagi._class_registry as registry
from lionagi.ln import _utils as ln_utils


class _CustomImportError(ImportError):
    pass


def _failure(kind):
    if kind == "attribute":
        return AttributeError("module attribute failed")
    cls = {
        "plain": ImportError,
        "subclass": _CustomImportError,
        "missing": ModuleNotFoundError,
    }[kind]
    return cls("module initialization failed", name="dependency", path="/fixture/dependency.py")


def _module(monkeypatch, name, **attributes):
    module = types.ModuleType(name)
    vars(module).update(attributes)
    monkeypatch.setitem(sys.modules, name, module)
    return module


@pytest.fixture
def isolated_registry(monkeypatch):
    monkeypatch.setattr(registry, "LION_CLASS_REGISTRY", {})
    monkeypatch.setattr(registry, "_BUILTIN_MODULES", ())
    monkeypatch.setattr(ln_utils, "_TYPE_CACHE", {})
    monkeypatch.setattr(ln_utils, "_ALLOWED_MODULE_PREFIXES", {"lionagi."})
    # `lionagi.ln` loads a name at its first use, and a test that counts imports must not count that one
    assert registry.ln.import_module is ln_utils.import_module
    return registry


@pytest.fixture
def package_with_child(tmp_path, monkeypatch):
    children = []

    def make(name):
        directory = tmp_path / name.rsplit(".", 1)[-1]
        directory.mkdir()
        marker = directory / "child-executed"
        (directory / "selected.py").write_text(
            "from pathlib import Path\n" + f"Path({str(marker)!r}).write_text('loaded')\n"
        )
        module = _module(monkeypatch, name, __path__=[str(directory)])
        child = name + ".selected"
        assert child not in sys.modules
        children.append(child)
        return module, marker, child

    try:
        yield make
    finally:
        for child in children:
            sys.modules.pop(child, None)


class TestBuiltinClassFallbackBehavior:
    def test_exact_registry_hit_precedes_module_loading(self, monkeypatch, isolated_registry):
        selected = type("Selected", (), {})
        isolated_registry.LION_CLASS_REGISTRY["Selected"] = selected
        calls = []

        def unexpected(name, package=None):
            calls.append(name)
            raise AssertionError("an exact registry hit must not load a module")

        with monkeypatch.context() as patch:
            patch.setattr(importlib, "import_module", unexpected)
            result = isolated_registry.get_class("Selected")
        assert result is selected
        assert isolated_registry.LION_CLASS_REGISTRY == {"Selected": selected}
        assert calls == []

    @pytest.mark.parametrize("kind", ["plain", "subclass", "missing"])
    def test_import_failure_does_not_prevent_later_success(
        self, monkeypatch, isolated_registry, kind
    ):
        failed_name = "lionagi._fallback_failed_contract"
        found_name = "lionagi._fallback_found_contract"
        selected = type("Selected", (), {"__module__": found_name})
        _module(monkeypatch, found_name, Selected=selected)
        monkeypatch.setattr(
            isolated_registry, "_BUILTIN_MODULES", (failed_name, found_name, "never_loaded")
        )
        failure = _failure(kind)
        actual_import = importlib.import_module
        calls = []

        def observe(name, package=None):
            calls.append(name)
            if name == failed_name:
                raise failure
            return actual_import(name, package=package)

        with monkeypatch.context() as patch:
            patch.setattr(importlib, "import_module", observe)
            result = isolated_registry.get_class("Selected")
        assert result is selected
        assert calls == [failed_name, found_name]
        assert isolated_registry.LION_CLASS_REGISTRY == {}

    def test_foreign_and_nonclass_attributes_do_not_win_before_a_builtin(
        self, monkeypatch, isolated_registry
    ):
        foreign = type("Selected", (), {"__module__": "foreign_models"})
        selected = type("Selected", (), {"__module__": "lionagi._defined_contract"})
        modules = (
            _module(monkeypatch, "lionagi._foreign_contract", Selected=foreign),
            _module(monkeypatch, "lionagi._nonclass_contract", Selected=object()),
            _module(monkeypatch, "lionagi._defined_contract", Selected=selected),
        )
        monkeypatch.setattr(
            isolated_registry, "_BUILTIN_MODULES", tuple(module.__name__ for module in modules)
        )
        isolated_registry.LION_CLASS_REGISTRY["legacy.Selected"] = foreign
        assert isolated_registry.get_class("Selected") is selected

    def test_cached_builtin_module_is_read_again_without_caching_its_class(
        self, monkeypatch, isolated_registry
    ):
        name = "lionagi._changing_builtin_contract"
        first = type("Selected", (), {"__module__": name})
        second = type("Selected", (), {"__module__": name})
        module = _module(monkeypatch, name, Selected=first)
        monkeypatch.setattr(isolated_registry, "_BUILTIN_MODULES", (name,))
        assert isolated_registry.get_class("Selected") is first
        module.Selected = second
        assert isolated_registry.get_class("Selected") is second
        assert sys.modules[name] is module
        assert isolated_registry.LION_CLASS_REGISTRY == {}

    def test_registry_suffix_remains_available_after_failed_builtin_imports(
        self, monkeypatch, isolated_registry
    ):
        selected = type("Selected", (), {"__module__": "external_models"})
        isolated_registry.LION_CLASS_REGISTRY["legacy.Selected"] = selected
        monkeypatch.setattr(isolated_registry, "_BUILTIN_MODULES", ("unavailable_builtin",))
        calls = []

        def fail(name, package=None):
            calls.append(name)
            raise ImportError("built-in unavailable")

        with monkeypatch.context() as patch:
            patch.setattr(importlib, "import_module", fail)
            result = isolated_registry.get_class("Selected")
        assert result is selected
        assert calls == ["unavailable_builtin"]

    def test_missing_attribute_does_not_load_a_package_child(
        self, monkeypatch, isolated_registry, package_with_child
    ):
        module, marker, child = package_with_child("lionagi._builtin_package_contract")
        monkeypatch.setattr(isolated_registry, "_BUILTIN_MODULES", (module.__name__,))
        actual_import = importlib.import_module
        calls = []

        def observe(name, package=None):
            calls.append(name)
            return actual_import(name, package=package)

        with monkeypatch.context() as patch:
            patch.setattr(importlib, "import_module", observe)
            with pytest.raises(ValueError):
                isolated_registry.get_class("selected")
        assert calls == [module.__name__]
        assert child not in sys.modules
        assert not marker.exists()

    @pytest.mark.parametrize("kind", ["plain", "subclass", "missing"])
    def test_failed_builtin_imports_do_not_replace_the_final_bare_name_error(
        self, monkeypatch, isolated_registry, kind
    ):
        monkeypatch.setattr(isolated_registry, "_BUILTIN_MODULES", ("missing_builtin",))
        failure = _failure(kind)

        def fail(name, package=None):
            raise failure

        with monkeypatch.context() as patch:
            patch.setattr(importlib, "import_module", fail)
            with pytest.raises(ValueError) as caught:
                isolated_registry.get_class("AbsentContractClass")
        assert type(caught.value) is ValueError
        assert str(caught.value) == (
            "Unable to find class 'AbsentContractClass': a bare name resolves only to a class "
            "in lionagi's built-in modules or in LION_CLASS_REGISTRY; give its dotted path"
        )
        assert caught.value.__cause__ is None
        assert caught.value.__context__ is None

    @pytest.mark.parametrize("kind", ["plain", "subclass", "missing"])
    def test_skipped_builtin_error_does_not_replace_the_dotted_load_cause(
        self, monkeypatch, isolated_registry, kind
    ):
        requested = "lionagi._missing_dotted_contract"
        class_name = requested + ".AbsentContractClass"
        monkeypatch.delitem(sys.modules, requested, raising=False)
        monkeypatch.setattr(isolated_registry, "_BUILTIN_MODULES", ("missing_builtin",))
        original = _failure(kind)
        root_cause = RuntimeError("dependency root cause")
        original.__cause__ = root_cause
        skipped = ImportError("a different built-in failed", name="builtin_dependency")
        calls = []

        def fail(name, package=None):
            calls.append(name)
            if name == requested:
                raise original
            assert name == "missing_builtin"
            raise skipped

        with monkeypatch.context() as patch:
            patch.setattr(importlib, "import_module", fail)
            with pytest.raises(ValueError) as caught:
                isolated_registry.get_class(class_name)
        assert calls == [requested, "missing_builtin"]
        assert type(caught.value) is ValueError
        assert str(caught.value) == (
            f"Unable to find class '{class_name}': no class of that name loads from that "
            "module path; if the class has moved, give its current dotted path "
            "(loading it failed: module initialization failed)"
        )
        load_error = caught.value.__cause__
        assert type(load_error) is ValueError
        assert str(load_error) == (
            f"Failed to load type '{class_name}': module initialization failed"
        )
        assert load_error.__cause__ is original
        assert type(original) is type(_failure(kind))
        assert str(original) == "module initialization failed"
        assert original.name == "dependency"
        assert original.path == "/fixture/dependency.py"
        assert original.__cause__ is root_cause
        assert ln_utils._TYPE_CACHE == {}
