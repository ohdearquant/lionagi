# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""What class saved data may become: a module is imported for a name only under an allowed prefix, and `from_dict`
gives the class it is called on or one under it (ADR-0001 Amendment 1, ADR-0166)."""

import re
import sys
from pathlib import Path
from types import ModuleType
from typing import ClassVar

import pytest

from lionagi import Branch, _class_registry
from lionagi._class_registry import get_class
from lionagi.ln import _utils
from lionagi.protocols.generic.element import Element
from lionagi.protocols.messages import Instruction, Message


class Job(Element):
    note: str = ""


class SmallJob(Job):
    pass


class Loud(Job):
    ran: ClassVar[list[str]] = []

    def model_post_init(self, _context):
        self.ran.append("made")

    @classmethod
    def from_dict(cls, data):
        cls.ran.append("from_dict")
        return super().from_dict(data)


class Own(Element):
    note: str = ""
    calls: ClassVar[list[dict]] = []

    @staticmethod
    def from_dict(data):
        Own.calls.append(data)
        return Own.model_validate(data | {"note": "by its own"})


class OwnThroughSuper(Own):
    @staticmethod
    def from_dict(data):
        Own.calls.append(data)
        return super(Own, OwnThroughSuper).from_dict(data | {"note": "by its own"})


class NoElement:
    called = False

    @classmethod
    def from_dict(cls, data):
        cls.called = True


def _named(lion_class) -> dict:
    return {"metadata": {"lion_class": lion_class}}


@pytest.fixture(autouse=True)
def _quiet():
    Loud.ran.clear()
    Own.calls.clear()


@pytest.fixture
def package(tmp_path, monkeypatch):
    """A package `zz` that can be imported and is not: `zz.sub.jobs.Kept` is a class, `zz.sub.broken` raises."""
    (tmp_path / "zz/sub").mkdir(parents=True)
    for name, text in {
        "__init__": "",
        "sub/__init__": "",
        "sub/jobs": "from lionagi.protocols.generic.element import Element\nclass Kept(Element): pass\n",
        "sub/broken": "raise ImportError('it needs a package')\n",
        "sub/worse": "raise RuntimeError('it broke')\n",
    }.items():
        (tmp_path / f"zz/{name}.py").write_text(text)
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setattr(_utils, "_ALLOWED_MODULE_PREFIXES", {"lionagi."})
    monkeypatch.setattr(_utils, "_TYPE_CACHE", {})
    yield lambda: sorted(name for name in sys.modules if name.partition(".")[0] == "zz")
    for name in [name for name in sys.modules if name.partition(".")[0] == "zz"]:
        del sys.modules[name]


# what is imported for a name


def test_a_module_is_imported_only_under_an_allowed_prefix(package):
    saved = _named("zz.sub.jobs.Kept")
    with pytest.raises(ValueError, match="cannot be loaded") as refused:
        Element.from_dict(saved)
    assert package() == []
    assert 'register_type_prefix("mypkg."), the last dot included' in str(refused.value)
    assert "not in allowed prefixes" in str(refused.value)

    _utils.register_type_prefix("zz.sub.")
    assert type(Element.from_dict(saved)).__name__ == "Kept"
    # python imports the packages above a module first, the one above the prefix too
    assert package() == ["zz", "zz.sub", "zz.sub.jobs"]


@pytest.mark.parametrize(
    ("module", "why"),
    [("broken", "it needs a package"), ("worse", "it broke"), ("none", "No module")],
)
def test_a_module_that_does_not_import_says_why(package, module, why):
    _utils.register_type_prefix("zz.")
    with pytest.raises(
        ValueError, match=f"cannot be loaded: .*loading it failed: .*{why}"
    ) as refused:
        Element.from_dict(_named(f"zz.sub.{module}.Kept"))
    assert refused.value.__cause__.__cause__ is not None


@pytest.mark.parametrize(
    "name", ["", ".", "zz.", ".Kept", "zz..Kept", "zz.sub.jobs.", "lionagi.", "lionagi..Element"]
)
def test_a_name_with_an_empty_part_is_refused_and_imports_nothing(package, name):
    _utils.register_type_prefix("zz.")
    with pytest.raises(ValueError, match="not a dotted class path"):
        get_class(name)
    assert package() == []


def test_of_a_module_outside_only_the_classes_it_holds_are_read(monkeypatch, package):
    asked = []
    module = ModuleType("zz")
    module.Held, module.make = Job, asked.append
    module.__getattr__ = lambda name: asked.append(name) or Job
    monkeypatch.setitem(sys.modules, "zz", module)
    assert get_class("zz.Held") is Job
    for name in ("zz.make", "zz.Other", "zz.Held.Inner"):
        with pytest.raises(ValueError, match="at the top of a module that is imported already"):
            get_class(name)
    assert asked == []
    _utils.register_type_prefix("zz.")
    assert get_class("zz.Other") is Job


def test_what_is_no_module_is_not_read(monkeypatch):
    class Anything:
        def __getattr__(self, name):
            raise AssertionError(name)

    monkeypatch.setitem(sys.modules, "zz", Anything())
    monkeypatch.setitem(sys.modules, "lionagi.zz", Anything())
    with pytest.raises(ValueError, match="Unable to find class"):
        get_class("zz.Kept")
    assert get_class("lionagi.zz.Instruction") is Instruction


@pytest.mark.parametrize(
    "name",
    [
        "zz.old.Instruction",
        "sys.Element",
        "zz.old.Node",
        "lionagi.old.Kept",
        "lionagi.old.UUID",
        "UUID",
        "Kept",
    ],
)
def test_only_a_name_of_lionagis_is_looked_for_by_its_last_part(package, name):
    _utils.register_type_prefix("zz.")
    get_class("zz.sub.jobs.Kept")
    with pytest.raises(ValueError, match="give its (current|dotted) path"):
        get_class(name)


# what is made of it


@pytest.mark.parametrize("kind", [Job, SmallJob])
def test_a_class_loads_itself_and_what_is_under_it(kind):
    one = kind(note="kept")
    for read in (
        Element.from_dict(one.to_dict()),
        Job.from_dict(one.to_dict()),
        Job.from_json(one.to_json()),
    ):
        assert type(read) is kind
        assert (read.id, read.note) == (one.id, "kept")
    assert type(Job.from_dict(Element().to_dict())) is Job


@pytest.mark.parametrize("asked", [SmallJob, Own, Message])
def test_a_class_refuses_data_of_another_before_it_is_made(asked):
    saved = Loud(note="kept").to_dict()
    Loud.ran.clear()
    read = super(Own, Own).from_dict if asked is Own else asked.from_dict
    with pytest.raises(
        ValueError, match=f"Loud' is not {asked.__name__} or a subclass of it"
    ) as no:
        read(saved)
    assert "kept" not in str(no.value) and Loud.ran == []


def test_a_class_refuses_data_of_the_class_above_it():
    with pytest.raises(ValueError, match="is not SmallJob or a subclass of it"):
        SmallJob.from_dict(Job().to_dict())


def test_a_saved_branch_makes_nothing_but_messages_of_its_messages():
    saved = Branch(system="Be brief.").to_dict()
    other = Loud().to_dict()
    saved["messages"]["collections"].append(other)
    saved["messages"]["progression"]["order"].append(other["id"])
    Loud.ran.clear()
    with pytest.raises(ValueError, match="is not Message or a subclass of it"):
        Branch.from_dict(saved)
    assert Loud.ran == []


def test_a_class_that_is_no_element_is_refused_before_it_is_called():
    with pytest.raises(ValueError, match="not an Element subclass"):
        Element.from_dict(_named(f"{__name__}.NoElement"))
    assert NoElement.called is False


@pytest.mark.parametrize("kind", [Own, OwnThroughSuper])
@pytest.mark.parametrize("through", [Element, None])
def test_a_from_dict_of_its_own_restores_the_class_and_runs_once(kind, through):
    one = kind(note="kept")
    read = (through or kind).from_dict(one.to_dict())
    assert (type(read), read.id, read.note) == (kind, one.id, "by its own")
    assert len(Own.calls) == 1


def test_model_validate_makes_the_class_it_is_called_on_and_no_other():
    assert type(Job.model_validate(Job().to_dict())) is Job
    named = _named(Loud.class_name(full=True))
    for other in (named, Element().to_dict()):
        with pytest.raises(ValueError, match="Metadata class mismatch"):
            Job.model_validate(other)
    assert Loud.ran == []
    assert type(Job.from_dict(named)) is Loud and Loud.ran == ["from_dict", "made"]


def test_a_class_made_inside_a_function_loads_through_itself_alone():
    class Inside(Job):
        pass

    saved = Inside(note="kept").to_dict()
    with pytest.raises(ValueError, match="at the top of a module"):
        Element.from_dict(saved)
    assert type(Inside.from_dict(saved)) is Inside


# what is said


@pytest.mark.parametrize("lion_class", [7, None, ["a.B"], type("L" * 5000, (), {})()])
def test_a_name_that_is_not_a_string_is_refused(lion_class):
    with pytest.raises(ValueError, match="must be a string") as refused:
        Element.from_dict(_named(lion_class))
    assert len(str(refused.value)) < 300


def test_a_long_name_is_cut(monkeypatch):
    long = "x" * 5000
    monkeypatch.setitem(sys.modules, "zz", ModuleType("zz"))
    setattr(sys.modules["zz"], long, NoElement)
    for name in (f"lionagi.{long}.Kept", f"zz.{long}", long, "zz." * 5000 + "Kept"):
        with pytest.raises(ValueError, match="more characters]") as refused:
            Element.from_dict(_named(name))
        assert len(str(refused.value)) < 1000


@pytest.mark.parametrize(
    "name",
    ["Node", *(f"lionagi.protocols.graph.{n.lower()}.{n}" for n in ("Node", "Edge", "Graph"))],
)
def test_a_saved_graph_class_is_refused_with_the_guide_named(name):
    with pytest.raises(ValueError, match="has no such class") as refused:
        Element.from_dict(_named(name))
    [guide] = re.findall(r"docs/\S+\.md", str(refused.value))
    told = (Path(__file__).parents[3] / guide).read_text(encoding="utf-8")
    assert "saved `Graph`, `Edge` or `Node`" in told
    assert not {*_class_registry._LEFT} & {*_class_registry._BUILTIN_MODULES}
