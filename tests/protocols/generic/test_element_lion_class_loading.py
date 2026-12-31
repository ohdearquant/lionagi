# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Element.from_dict resolves ``lion_class`` importing a module only under an allowed
prefix, and only to the class asked for or one under it."""

from __future__ import annotations

import re
import sys
import time
import types
from pathlib import Path
from typing import Annotated, Any, ClassVar, ForwardRef, Literal, Optional, Union

import pytest

from lionagi import Branch, _class_registry
from lionagi._class_registry import get_class
from lionagi._errors import ValidationError
from lionagi.ln import _utils
from lionagi.protocols.generic.element import Element
from lionagi.protocols.messages import Message

_MODULE = "lion_class_loading_probe"


class LocalElement(Element):
    note: str = ""


class UnderLocalElement(LocalElement):
    pass


class OtherElement(Element):
    made: ClassVar[int] = 0
    note: str = ""

    def model_post_init(self, _context):
        type(self).made += 1


class StaticFromDictElement(Element):
    note: str = ""

    @staticmethod
    def from_dict(data):
        data = dict(data)
        data["note"] = "restored by its own from_dict"
        return StaticFromDictElement.model_validate(data)


SUPER_FROM_DICT_CALLS: list = []


class SuperFromDictElement(Element):
    note: str = ""

    @staticmethod
    def from_dict(data):
        SUPER_FROM_DICT_CALLS.append(data)
        data = dict(data)
        data["note"] = "restored through super()"
        return super(SuperFromDictElement, SuperFromDictElement).from_dict(data)


class RaisingReprMeta(type):
    def __repr__(cls):
        raise RuntimeError("no repr for this class")


class RaisingReprClass(metaclass=RaisingReprMeta):
    pass


class RaisingReprStr(str):
    def __repr__(self):
        raise RuntimeError("no repr for this string")


class RaisingRepr:
    def __repr__(self):
        raise RuntimeError("no repr for this instance")


class NotAnElement:
    called = False

    @classmethod
    def from_dict(cls, data):
        cls.called = True
        return cls()


@pytest.fixture
def probe_module(tmp_path, monkeypatch):
    """A module on sys.path, not yet imported, that records being imported."""
    marker = tmp_path / "imported"
    (tmp_path / f"{_MODULE}.py").write_text(
        "from pathlib import Path\n"
        "from lionagi.protocols.generic.element import Element\n"
        f"Path({str(marker)!r}).write_text('yes')\n"
        "class Thing(Element):\n"
        "    pass\n"
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.delitem(sys.modules, _MODULE, raising=False)
    monkeypatch.setattr(_utils, "_ALLOWED_MODULE_PREFIXES", set(_utils._DEFAULT_ALLOWED_PREFIXES))
    monkeypatch.setattr(_utils, "_TYPE_CACHE", {})
    yield marker
    sys.modules.pop(_MODULE, None)


def _dumped(lion_class) -> dict:
    data = Element().to_dict(mode="python")
    data["metadata"]["lion_class"] = lion_class
    return data


def test_a_module_outside_the_allowed_prefixes_is_not_imported(probe_module):
    with pytest.raises(ValueError, match="cannot be loaded"):
        Element.from_dict(_dumped(f"{_MODULE}.Thing"))
    assert not probe_module.exists()
    assert _MODULE not in sys.modules


def test_the_same_module_loads_once_its_prefix_is_allowed(probe_module):
    _utils.register_type_prefix(f"{_MODULE}.")
    restored = Element.from_dict(_dumped(f"{_MODULE}.Thing"))
    assert type(restored).__name__ == "Thing"
    assert probe_module.read_text() == "yes"


def test_a_module_under_an_allowed_prefix_that_fails_to_import_says_why(tmp_path, monkeypatch):
    broken = "lion_class_broken_probe"
    (tmp_path / f"{broken}.py").write_text("raise ImportError('needs an optional dependency')\n")
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.delitem(sys.modules, broken, raising=False)
    monkeypatch.setattr(_utils, "_ALLOWED_MODULE_PREFIXES", set(_utils._DEFAULT_ALLOWED_PREFIXES))
    monkeypatch.setattr(_utils, "_TYPE_CACHE", {})
    _utils.register_type_prefix(f"{broken}.")
    try:
        with pytest.raises(
            ValueError,
            match="cannot be loaded: .*loading it failed: .*needs an optional dependency",
        ) as raised:
            Element.from_dict(_dumped(f"{broken}.Thing"))
    finally:
        sys.modules.pop(broken, None)
    # Chained from get_class's own error, which holds the remedy and the reason.
    cause = raised.value.__cause__
    assert isinstance(cause, ValueError)
    assert str(raised.value).endswith(str(cause))


def test_an_element_subclass_already_imported_still_round_trips():
    original = LocalElement(note="kept")
    restored = Element.from_dict(original.to_dict(mode="python"))
    assert type(restored) is LocalElement
    assert restored.note == "kept"
    assert restored.id == original.id


def test_a_subclass_whose_from_dict_is_a_staticmethod_restores_through_it():
    original = StaticFromDictElement(note="kept")
    restored = Element.from_dict(original.to_dict(mode="python"))
    assert type(restored) is StaticFromDictElement
    assert restored.note == "restored by its own from_dict"
    assert restored.id == original.id


@pytest.mark.parametrize("start", [Element, SuperFromDictElement], ids=["element", "itself"])
def test_a_staticmethod_from_dict_that_calls_super_restores_from_either_class(start):
    original = SuperFromDictElement(note="kept")
    restored = start.from_dict(original.to_dict(mode="python"))
    assert type(restored) is SuperFromDictElement
    assert restored.note == "restored through super()"
    assert restored.id == original.id


@pytest.mark.parametrize("start", [Element, SuperFromDictElement], ids=["element", "itself"])
def test_a_from_dict_that_calls_super_runs_once_per_restore(start):
    SUPER_FROM_DICT_CALLS.clear()
    start.from_dict(SuperFromDictElement(note="kept").to_dict(mode="python"))
    assert len(SUPER_FROM_DICT_CALLS) == 1


def test_a_type_outside_the_element_hierarchy_is_refused_before_it_is_called():
    NotAnElement.called = False
    with pytest.raises(ValueError, match="not an Element subclass"):
        Element.from_dict(_dumped(f"{__name__}.NotAnElement"))
    assert NotAnElement.called is False


def test_a_class_loads_itself_and_what_is_under_it():
    for kind in (LocalElement, UnderLocalElement):
        assert type(LocalElement.from_dict(kind(note="kept").to_dict())) is kind
        assert type(LocalElement.from_json(kind(note="kept").to_json())) is kind
    assert type(LocalElement.from_dict(Element().to_dict())) is LocalElement


@pytest.mark.parametrize("asked", [LocalElement, UnderLocalElement, Message])
def test_a_class_refuses_saved_data_of_another_before_it_is_made(asked):
    saved = OtherElement(note="kept").to_dict()
    OtherElement.made = 0
    with pytest.raises(ValueError, match=f"is not {asked.__name__} or a subclass of it") as raised:
        asked.from_dict(saved)
    assert "OtherElement" in str(raised.value) and "kept" not in str(raised.value)
    assert OtherElement.made == 0
    assert type(Element.from_dict(saved)) is OtherElement and OtherElement.made == 1


def test_a_class_refuses_saved_data_of_the_class_above_it():
    with pytest.raises(ValueError, match="is not UnderLocalElement or a subclass of it"):
        UnderLocalElement.from_dict(LocalElement().to_dict())


def test_a_saved_branch_makes_nothing_but_messages_of_its_messages():
    saved = Branch(system="Be brief.").to_dict()
    assert len(Branch.from_dict(saved).messages) == 1
    other = OtherElement().to_dict()
    saved["messages"]["collections"].append(other)
    saved["messages"]["progression"]["order"].append(other["id"])
    OtherElement.made = 0
    with pytest.raises(ValueError, match="is not Message or a subclass of it"):
        Branch.from_dict(saved)
    assert OtherElement.made == 0


@pytest.mark.parametrize("lion_class", [7, None, ["a.B"]])
def test_a_lion_class_that_is_not_a_string_is_refused(lion_class):
    with pytest.raises(ValueError, match="must be a string"):
        Element.from_dict(_dumped(lion_class))


@pytest.mark.parametrize(
    "lion_class",
    ["lion_class_unimported_zz.Instruction", "lion_class_unimported_zz.Node", "sys.Element"],
)
def test_a_dotted_name_outside_the_prefixes_does_not_fall_back_to_its_short_name(lion_class):
    with pytest.raises(ValueError, match="Unable to find class") as raised:
        get_class(lion_class)
    # Chained from the refused load, so the reason survives beside the remedy.
    assert "not in allowed prefixes" in str(raised.value.__cause__)
    with pytest.raises(ValueError, match="cannot be loaded"):
        Element.from_dict(_dumped(lion_class))
    assert "lion_class_unimported_zz" not in sys.modules


def test_a_built_in_lionagi_class_whose_module_moved_still_resolves_by_its_short_name():
    from lionagi.protocols.messages.instruction import Instruction

    assert get_class("lionagi.no_such_module_zz.Instruction") is Instruction


@pytest.mark.parametrize(
    "lion_class",
    [
        "",
        ".",
        "untrusted.",
        "lionagi.",
        ".Foo",
        ".LocalElement",
        "lionagi..Element",
        "probe..LocalElement",
    ],
)
def test_a_name_with_an_empty_module_or_class_part_is_refused(lion_class, monkeypatch):
    loads = []
    monkeypatch.setattr(_class_registry, "load_type_from_string", loads.append)
    with pytest.raises(ValueError, match="Unable to find class .*not a dotted class path"):
        get_class(lion_class)
    assert loads == []


def test_a_module_level_getattr_outside_the_prefixes_is_not_called(monkeypatch):
    calls = []
    lazy = types.ModuleType("lion_class_lazy_zz")

    def lazy_getattr(name):
        calls.append(name)
        return LocalElement

    lazy.__getattr__ = lazy_getattr
    monkeypatch.setitem(sys.modules, "lion_class_lazy_zz", lazy)
    with pytest.raises(ValueError, match="cannot be loaded"):
        Element.from_dict(_dumped("lion_class_lazy_zz.Thing"))
    assert calls == []


def test_a_module_attribute_that_is_not_a_type_is_refused_and_not_called(monkeypatch):
    calls = []
    module = types.ModuleType("lion_class_attr_zz")
    module.make = lambda *a, **k: calls.append(a) or LocalElement()
    monkeypatch.setitem(sys.modules, "lion_class_attr_zz", module)
    with pytest.raises(ValueError, match="cannot be loaded"):
        Element.from_dict(_dumped("lion_class_attr_zz.make"))
    assert calls == []


_OUTSIDE = "lion_class_outside_zz"


@pytest.fixture
def outside_element(tmp_path, monkeypatch):
    """An Element subclass in an imported module outside the allowed prefixes."""
    import importlib

    (tmp_path / f"{_OUTSIDE}.py").write_text(
        "from lionagi.protocols.generic.element import Element\n"
        "class External(Element):\n    content: object = None\n"
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setattr(_utils, "_ALLOWED_MODULE_PREFIXES", set(_utils._DEFAULT_ALLOWED_PREFIXES))
    monkeypatch.setattr(_utils, "_TYPE_CACHE", {})
    yield importlib.import_module(_OUTSIDE).External
    sys.modules.pop(_OUTSIDE, None)


def test_a_class_outside_the_prefixes_loads_once_its_module_is_imported(outside_element):
    saved = outside_element(content={"a": 1}).to_dict(mode="json")
    read = Element.from_dict(saved)
    assert type(read) is outside_element and read.content == {"a": 1}
    del sys.modules[_OUTSIDE]
    with pytest.raises(ValueError, match="import that module first"):
        Element.from_dict(saved)
    assert _OUTSIDE not in sys.modules


def test_a_lionagi_name_does_not_fall_back_to_a_class_outside_lionagi(outside_element):
    assert get_class(f"{_OUTSIDE}.External") is outside_element
    with pytest.raises(ValueError, match="Unable to find class"):
        get_class("lionagi.no_such_module_zz.External")
    with pytest.raises(ValueError, match="cannot be loaded"):
        Element.from_dict(_dumped("lionagi.no_such_module_zz.External"))


@pytest.mark.parametrize("name", ["External", "Instruction", "Element", "Node"])
def test_a_name_under_an_allowed_prefix_is_not_looked_for_anywhere_else(outside_element, name):
    _utils.register_type_prefix(f"{_OUTSIDE}.")
    with pytest.raises(ValueError, match="give its current dotted path"):
        get_class(f"{_OUTSIDE}.moved_zz.{name}")


@pytest.mark.parametrize("short", ["Path", "BaseModel", "UUID"])
def test_a_name_does_not_resolve_to_a_type_a_built_in_module_imports(short):
    import importlib

    from lionagi._class_registry import _BUILTIN_MODULES

    held = [getattr(importlib.import_module(m), short, None) for m in _BUILTIN_MODULES]
    assert any(isinstance(t, type) and not t.__module__.startswith("lionagi.") for t in held)
    for name in (short, f"lionagi.no_such_mod_zz.{short}"):
        with pytest.raises(ValueError, match="Unable to find class"):
            get_class(name)


class _SlottedProxy:
    __slots__ = ()
    calls: list[str] = []

    def __getattr__(self, name):
        _SlottedProxy.calls.append(name)
        return LocalElement


def test_a_non_module_in_sys_modules_is_skipped_not_read(monkeypatch):
    from lionagi.protocols.messages.instruction import Instruction

    _SlottedProxy.calls = []
    monkeypatch.setitem(sys.modules, "lion_class_nonmod_zz", object())
    monkeypatch.setitem(sys.modules, "lion_class_proxy_zz", _SlottedProxy())
    monkeypatch.setitem(sys.modules, "lionagi.lion_class_removed_zz", object())
    names = (
        "lion_class_nonmod_zz.Thing",
        "lion_class_proxy_zz.Thing",
        # Three parts: the check for a nested class reads the first part as a module.
        "lion_class_nonmod_zz.Cls.Inner",
        "lion_class_proxy_zz.Cls.Inner",
    )
    for name in names:
        with pytest.raises(ValueError, match="Unable to find class"):
            get_class(name)
    assert _SlottedProxy.calls == []
    assert get_class("lionagi.lion_class_removed_zz.Instruction") is Instruction


def test_a_name_ending_in_a_dot_imports_nothing_under_an_allowed_prefix(probe_module):
    _utils.register_type_prefix(f"{_MODULE}.")
    with pytest.raises(ValueError, match="Unable to find class"):
        get_class(f"{_MODULE}.")
    assert not probe_module.exists()
    assert _MODULE not in sys.modules


class _UnreadableModule(type):
    @property
    def __module__(cls):
        raise AttributeError("__module__")


def test_a_class_whose_module_cannot_be_read_does_not_fall_back(monkeypatch):
    import importlib

    builtin = importlib.import_module(_class_registry._BUILTIN_MODULES[0])
    unlisted = _UnreadableModule("UnlistedModuleZz", (), {})
    monkeypatch.setattr(builtin, "UnlistedModuleZz", unlisted, raising=False)
    with pytest.raises(ValueError, match="Unable to find class"):
        get_class("UnlistedModuleZz")


@pytest.mark.parametrize(
    ("name", "says"),
    [
        ("", "not a dotted class path or a class name"),
        ("lionagi.", "not a dotted class path or a class name"),
        ("NoSuchClassZz", "give its dotted path"),
        ("lionagi.no_such_mod_zz.Thing", "no class of that name loads from that module path"),
        ("json.NoSuchClassZz", "its module is imported and holds no class of that name"),
        (f"{_MODULE}.Thing", "allow its package with lionagi.ln.register_type_prefix()"),
    ],
)
def test_the_not_found_remedy_fits_the_shape_of_the_name(name, says, probe_module):
    with pytest.raises(ValueError) as raised:
        get_class(name)
    assert says in str(raised.value)
    if not says.startswith("allow"):
        assert "register_type_prefix" not in str(raised.value)
    assert not probe_module.exists()


@pytest.mark.parametrize("name", ["Nope", "nosuch.Foo", f"{__name__}.NotAnElement"])
def test_a_lion_class_string_whose_repr_raises_is_quoted_by_its_text(name):
    with pytest.raises(ValueError) as exc:
        Element.from_dict(_dumped(RaisingReprStr(name)))
    assert f"'{name}'" in str(exc.value)


def test_a_lion_class_type_name_is_cut_in_the_message():
    member = type("L" * 5000, (), {})()
    with pytest.raises(ValueError, match="must be a string") as exc:
        Element.from_dict(_dumped(member))
    assert len(str(exc.value)) < _class_registry._SHOWN + 80


def test_a_name_under_a_subpackage_prefix_imports_the_packages_above_it(tmp_path, monkeypatch):
    top = "lion_class_parent_zz"
    (tmp_path / top / "sub").mkdir(parents=True)
    (tmp_path / top / "__init__.py").write_text("")
    (tmp_path / top / "sub" / "__init__.py").write_text("")
    (tmp_path / top / "sub" / "thing.py").write_text(
        "from lionagi.protocols.generic.element import Element\nclass Thing(Element):\n    pass\n"
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setattr(_utils, "_ALLOWED_MODULE_PREFIXES", set(_utils._DEFAULT_ALLOWED_PREFIXES))
    monkeypatch.setattr(_utils, "_TYPE_CACHE", {})
    _utils.register_type_prefix(f"{top}.sub.")
    loaded = [top, f"{top}.sub", f"{top}.sub.thing"]
    try:
        assert not any(name in sys.modules for name in loaded)
        assert get_class(f"{top}.sub.thing.Thing").__name__ == "Thing"
        # Python imports a module's parent packages first, the one above the prefix too.
        assert all(name in sys.modules for name in loaded)
    finally:
        for name in loaded:
            sys.modules.pop(name, None)


def test_the_remedy_fits_a_nested_class_a_module_getattr_and_a_moved_class(monkeypatch):
    class Outer:
        class Inner(LocalElement):
            pass

    def supply(name):
        return LocalElement

    nest = types.ModuleType("lion_class_nest_zz")
    nest.Outer = Outer
    lazy = types.ModuleType("lion_class_getattr_zz")
    lazy.__getattr__ = supply
    monkeypatch.setitem(sys.modules, "lion_class_nest_zz", nest)
    monkeypatch.setitem(sys.modules, "lion_class_getattr_zz", lazy)
    monkeypatch.setattr(_utils, "_ALLOWED_MODULE_PREFIXES", set(_utils._DEFAULT_ALLOWED_PREFIXES))
    monkeypatch.setattr(_utils, "_TYPE_CACHE", {})
    remedies = {
        "lion_class_nest_zz.Outer.Inner": "has to be at the top of a module",
        "lion_class_getattr_zz.Thing": "module-level __getattr__",
        "lionagi.no_such_mod_zz.Thing": "give its current dotted path",
        "lion_class_unimported_zz.old.Thing": "give its current dotted path",
    }
    for name, remedy in remedies.items():
        with pytest.raises(ValueError) as raised:
            get_class(name)
        assert remedy in str(raised.value), name

    # Each remedy works: a prefix does not reach the nested class, the top of the module does.
    _utils.register_type_prefix("lion_class_nest_zz.")
    with pytest.raises(ValueError, match="has to be at the top of a module"):
        get_class("lion_class_nest_zz.Outer.Inner")
    nest.Inner = Outer.Inner
    assert get_class("lion_class_nest_zz.Inner") is Outer.Inner
    _utils.register_type_prefix("lion_class_getattr_zz.")
    assert get_class("lion_class_getattr_zz.Thing") is LocalElement


def test_a_long_name_is_cut_short_in_each_error():
    long_name = "lionagi." + "x" * 5000 + ".Thing"
    with pytest.raises(ValueError) as raised:
        Element.from_dict(_dumped(long_name))
    assert len(str(raised.value)) < 1000
    assert "more characters]" in str(raised.value)


def test_a_long_name_of_a_type_outside_the_element_hierarchy_is_cut_short(monkeypatch):
    long_name = "x" * 5000
    monkeypatch.setitem(sys.modules, "lion_class_long_zz", types.ModuleType("lion_class_long_zz"))
    setattr(sys.modules["lion_class_long_zz"], long_name, NotAnElement)
    long_name = f"lion_class_long_zz.{long_name}"
    with pytest.raises(ValueError, match="not an Element subclass") as refused:
        Element.from_dict(_dumped(long_name))
    assert len(str(refused.value)) < 1000
    assert "more characters]" in str(refused.value)


def test_a_name_of_many_parts_is_refused_in_one_pass_over_it():
    # Each leading part of the name is no module; tried one by one, joined anew each time,
    # 40,000 parts take seconds.
    many = "zz." * 40_000 + "Thing"
    started = time.perf_counter()
    with pytest.raises(ValueError, match="cannot be loaded"):
        Element.from_dict(_dumped(many))
    assert time.perf_counter() - started < 1


def test_a_class_nested_under_the_deepest_imported_module_is_still_found(monkeypatch):
    class Outer:
        class Inner(LocalElement):
            pass

    parts = max(name.count(".") for name in list(sys.modules)) + 2
    module_name = ".".join(["lion_class_deep_zz"] * parts)
    nest = types.ModuleType(module_name)
    nest.Outer = Outer
    monkeypatch.setitem(sys.modules, module_name, nest)
    monkeypatch.setattr(_utils, "_ALLOWED_MODULE_PREFIXES", set(_utils._DEFAULT_ALLOWED_PREFIXES))
    monkeypatch.setattr(_utils, "_TYPE_CACHE", {})
    with pytest.raises(ValueError, match="has to be at the top of a module"):
        get_class(f"{module_name}.Outer.Inner")


def test_a_class_made_inside_a_function_loads_through_itself_alone():
    class Inside(LocalElement):
        pass

    saved = Inside(note="kept").to_dict()
    with pytest.raises(ValueError, match="made inside a function .*at the top of a module"):
        Element.from_dict(saved)
    read = Inside.from_dict(saved)
    assert type(read) is Inside and read.note == "kept"


@pytest.mark.parametrize(
    "name",
    [
        "Node",
        "Graph",
        "lionagi.protocols.graph.node.Node",
        "lionagi.protocols.graph.edge.Edge",
        "lionagi.protocols.graph.graph.Graph",
    ],
)
def test_a_saved_graph_class_is_refused_with_the_guide_named(name):
    with pytest.raises(ValueError) as raised:
        Element.from_dict(_dumped(name))
    said = str(raised.value)
    assert "has no such class" in said and "loading it failed" not in said
    root = Path(__file__).parents[3]
    (guide,) = re.findall(r"docs/\S+\.md", said)
    assert "saved `Graph`, `Edge` or `Node`" in (root / guide).read_text(encoding="utf-8")


def test_the_prefix_remedy_names_the_trailing_dot(probe_module, monkeypatch):
    def supply(name):
        return LocalElement

    lazy = types.ModuleType("lion_class_getattr_dot_zz")
    lazy.__getattr__ = supply
    monkeypatch.setitem(sys.modules, "lion_class_getattr_dot_zz", lazy)
    for name in (f"{_MODULE}.Thing", "lion_class_getattr_dot_zz.Thing"):
        with pytest.raises(ValueError) as raised:
            get_class(name)
        assert 'register_type_prefix(), giving its prefix with the trailing dot ("mypkg.")' in str(
            raised.value
        ), name

    # The prefix without its dot is refused, and with it the class loads.
    with pytest.raises(ValueError, match="Prefix must end with"):
        _utils.register_type_prefix(_MODULE)
    _utils.register_type_prefix(f"{_MODULE}.")
    assert get_class(f"{_MODULE}.Thing").__name__ == "Thing"


class _DoesSomething(LocalElement):
    ran: ClassVar[list[str]] = []

    def model_post_init(self, _context):
        self.ran.append("made")

    @classmethod
    def from_dict(cls, data):
        cls.ran.append("from_dict")
        return super().from_dict(data)


def test_model_validate_makes_the_class_it_is_called_on_and_no_other():
    own = LocalElement(note="kept").to_dict()
    assert type(LocalElement.model_validate(own)) is LocalElement
    data = own | {"metadata": {"lion_class": _DoesSomething.class_name(full=True)}}
    # from_dict makes the subclass that the data names
    assert type(LocalElement.from_dict(data)) is _DoesSomething
    assert _DoesSomething.ran == ["from_dict", "made"]
    _DoesSomething.ran.clear()
    with pytest.raises(ValueError, match="Metadata class mismatch"):
        LocalElement.model_validate(data)
    with pytest.raises(ValueError, match="Metadata class mismatch"):
        LocalElement.model_validate(Element().to_dict())
    assert _DoesSomething.ran == []
