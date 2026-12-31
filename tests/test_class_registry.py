# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Tests for lionagi/_class_registry.py: get_class, and lion_class round-trips (both
fully-qualified and legacy short names)."""

from typing import Any

import pytest

from lionagi.protocols.generic.element import Element


# At the top of the module, where get_class finds it by its full name.
class _Held(Element):
    content: Any = None


class TestGetClassHit:
    def test_a_class_of_an_imported_module_is_found_by_its_full_name(self):
        from lionagi._class_registry import get_class

        assert get_class(_Held.class_name(full=True)) is _Held


class TestGetClassMiss:
    """get_class raises ValueError for unknown class names."""

    def test_unknown_name_raises_value_error(self):
        from lionagi._class_registry import get_class

        with pytest.raises(ValueError, match="Unable to find class"):
            get_class("CompletelyNonexistentClass_xyz_abc_12345")

    def test_error_message_contains_class_name(self):
        from lionagi._class_registry import get_class

        class_name = "ThisClassDefinitelyDoesNotExist_99"
        with pytest.raises(ValueError) as exc_info:
            get_class(class_name)
        assert class_name in str(exc_info.value)

    def test_empty_string_raises_value_error(self):
        from lionagi._class_registry import get_class

        with pytest.raises(ValueError):
            get_class("")

    def test_unknown_dotted_path_raises_value_error(self):
        from lionagi._class_registry import get_class

        with pytest.raises(ValueError, match="Unable to find class"):
            get_class("lionagi.protocols.generic.element.NoSuchClass_xyz")


# Saved data from before full names holds a bare class name, e.g. "Instruction". get_class
# finds these in the modules where lionagi defines its Elements.


class TestGetClassShortNameFallback:
    """get_class resolves legacy short (unqualified) class names."""

    @pytest.mark.parametrize(
        "class_name",
        [
            "Element",
            "Message",
            "Instruction",
            "System",
            "ActionRequest",
            "ActionResponse",
            "AssistantResponse",
            "Log",
        ],
    )
    def test_short_name_resolves_to_correct_class(self, class_name):
        from lionagi._class_registry import get_class

        result = get_class(class_name)
        assert isinstance(result, type)
        assert result.__name__ == class_name

    def test_short_name_returns_same_object_as_direct_import(self):
        from lionagi._class_registry import get_class
        from lionagi.protocols.messages.instruction import Instruction

        result = get_class("Instruction")
        assert result is Instruction


class TestGetClassDottedPathFallback:
    """get_class imports a dotted "module.Class" path under an allowed prefix."""

    def test_dotted_path_resolves_via_import(self):
        from lionagi._class_registry import get_class
        from lionagi.protocols.messages.system import System

        assert get_class("lionagi.protocols.generic.element.Element") is Element
        assert get_class(System.class_name(full=True)) is System

    def test_dotted_path_import_failure_is_normalized_to_value_error(self, monkeypatch):
        import lionagi._class_registry as class_registry

        failure = RuntimeError("module initialization failed")

        def fail_import(*args, **kwargs):
            raise failure

        monkeypatch.setattr(class_registry, "load_type_from_string", fail_import)

        with pytest.raises(
            ValueError,
            match="Unable to find class .*loading it failed: module initialization failed",
        ) as raised:
            class_registry.get_class("lionagi.broken_module.UniqueRegistryClass")
        assert raised.value.__cause__ is failure

    def test_a_module_that_raises_on_import_surfaces_its_error(self, tmp_path, monkeypatch):
        import sys

        from lionagi._class_registry import get_class
        from lionagi.ln import _utils as ln_utils

        package = tmp_path / "zz_broken_pkg"
        package.mkdir()
        (package / "__init__.py").write_text("")
        (package / "models.py").write_text("raise ImportError('needs an optional dependency')\n")
        monkeypatch.syspath_prepend(str(tmp_path))
        monkeypatch.setattr(
            ln_utils, "_ALLOWED_MODULE_PREFIXES", set(ln_utils._DEFAULT_ALLOWED_PREFIXES)
        )
        monkeypatch.setattr(ln_utils, "_TYPE_CACHE", {})
        ln_utils.register_type_prefix("zz_broken_pkg.")

        try:
            with pytest.raises(ValueError, match="needs an optional dependency") as raised:
                get_class("zz_broken_pkg.models.Thing")
        finally:
            sys.modules.pop("zz_broken_pkg.models", None)
            sys.modules.pop("zz_broken_pkg", None)
        cause = raised.value.__cause__
        assert cause is not None
        assert isinstance(cause.__cause__, ImportError)


# Polymorphic round-trip (python mode)


class TestPolymorphicRoundTrip:
    """Serialize an Element subclass and deserialize via Element.from_dict.

    The lion_class key stored in metadata drives class resolution.
    """

    def test_round_trip_restores_original_type(self):
        from lionagi.protocols.generic.element import Element

        inst = _Held(content="payload")
        d = inst.to_dict()
        restored = Element.from_dict(d)
        assert type(restored) is _Held

    def test_round_trip_preserves_content(self):
        from lionagi.protocols.generic.element import Element

        inst = _Held(content={"key": "value", "num": 42})
        d = inst.to_dict()
        restored = Element.from_dict(d)
        assert restored.content == {"key": "value", "num": 42}

    def test_round_trip_preserves_id(self):
        from lionagi.protocols.generic.element import Element

        inst = _Held(content="id-test")
        d = inst.to_dict()
        restored = Element.from_dict(d)
        assert restored.id == inst.id

    def test_round_trip_preserves_created_at(self):
        from lionagi.protocols.generic.element import Element

        inst = _Held(content="ts-test")
        d = inst.to_dict()
        restored = Element.from_dict(d)
        assert restored.created_at == inst.created_at

    def test_element_base_class_round_trip(self):
        """Element itself (no subclass) round-trips correctly."""
        from lionagi.protocols.generic.element import Element

        inst = Element(metadata={"note": "base"})
        d = inst.to_dict()
        restored = Element.from_dict(d)
        assert type(restored) is Element
        assert restored.id == inst.id

    def test_metadata_lion_class_key_present_after_serialization(self):
        """to_dict must embed lion_class in metadata."""
        inst = _Held(content="meta-check")
        d = inst.to_dict()
        assert "lion_class" in d["metadata"]
        assert _Held.class_name(full=True) == d["metadata"]["lion_class"]

    def test_round_trip_via_json(self):
        """to_json / from_json preserves subclass type."""
        from lionagi.protocols.generic.element import Element

        inst = _Held(content="json-test")
        json_str = inst.to_json()
        restored = Element.from_json(json_str)
        assert type(restored) is _Held
        assert restored.id == inst.id


# db-mode round-trip (node_metadata key)


class TestDbModeRoundTrip:
    """to_dict(mode='db') stores metadata under 'node_metadata'; from_dict
    must handle that key for correct polymorphic dispatch."""

    def test_db_mode_produces_node_metadata_key(self):
        inst = _Held(content="db-key")
        d = inst.to_dict(mode="db")
        assert "node_metadata" in d
        assert "metadata" not in d

    def test_db_mode_embeds_lion_class(self):
        inst = _Held(content="db-meta")
        d = inst.to_dict(mode="db")
        assert "lion_class" in d["node_metadata"]

    def test_db_mode_round_trip_restores_type(self):
        from lionagi.protocols.generic.element import Element

        inst = _Held(content="db-round-trip")
        d = inst.to_dict(mode="db")
        restored = Element.from_dict(d)
        assert type(restored) is _Held

    def test_db_mode_round_trip_preserves_content(self):
        from lionagi.protocols.generic.element import Element

        inst = _Held(content="db-content-check")
        d = inst.to_dict(mode="db")
        restored = Element.from_dict(d)
        assert restored.content == "db-content-check"


# Legacy short-name lion_class round-trip for built-in message classes.
#
# HARD CONSTRAINT: old persisted `lion_class` strings must keep round-
# tripping whether they store the fully-qualified dotted path
# (e.g. "lionagi.protocols.messages.instruction.Instruction") or the bare
# legacy short name (e.g. "Instruction"), for every built-in Element
# subclass that ships with lionagi.


def _short_name_round_trip(inst):
    """Serialize inst, rewrite its metadata.lion_class to the bare class
    name, and confirm Element.from_dict still restores the correct type."""
    from lionagi.protocols.generic.element import Element

    d = inst.to_dict()
    d["metadata"]["lion_class"] = type(inst).__name__
    restored = Element.from_dict(d)
    assert type(restored) is type(inst)
    assert restored.id == inst.id
    return restored


class TestLegacyShortNameMessageRoundTrip:
    """Both full-qualified and legacy short-name lion_class values round-trip
    for every representative built-in message class."""

    def test_system_full_qualified(self):
        from lionagi.protocols.generic.element import Element
        from lionagi.protocols.messages.system import System

        inst = System(content={"system_message": "be helpful"})
        d = inst.to_dict()
        assert d["metadata"]["lion_class"] == System.class_name(full=True)
        restored = Element.from_dict(d)
        assert type(restored) is System

    def test_system_short_name(self):
        from lionagi.protocols.messages.system import System

        inst = System(content={"system_message": "be helpful"})
        restored = _short_name_round_trip(inst)
        assert restored.content.system_message == "be helpful"

    def test_instruction_full_qualified(self):
        from lionagi.protocols.generic.element import Element
        from lionagi.protocols.messages.instruction import Instruction

        inst = Instruction(
            content={"instruction": "do the thing"}, sender="user", recipient="assistant"
        )
        d = inst.to_dict()
        assert d["metadata"]["lion_class"] == Instruction.class_name(full=True)
        restored = Element.from_dict(d)
        assert type(restored) is Instruction

    def test_instruction_short_name(self):
        from lionagi.protocols.messages.instruction import Instruction

        inst = Instruction(
            content={"instruction": "do the thing"}, sender="user", recipient="assistant"
        )
        restored = _short_name_round_trip(inst)
        assert restored.sender == inst.sender

    def test_assistant_response_full_qualified(self):
        from lionagi.protocols.generic.element import Element
        from lionagi.protocols.messages.assistant_response import AssistantResponse

        inst = AssistantResponse(content={"assistant_response": "hello"})
        d = inst.to_dict()
        assert d["metadata"]["lion_class"] == AssistantResponse.class_name(full=True)
        restored = Element.from_dict(d)
        assert type(restored) is AssistantResponse

    def test_assistant_response_short_name(self):
        from lionagi.protocols.messages.assistant_response import AssistantResponse

        inst = AssistantResponse(content={"assistant_response": "hello"})
        restored = _short_name_round_trip(inst)
        assert restored.response == inst.response

    def test_action_request_full_qualified(self):
        from lionagi.protocols.generic.element import Element
        from lionagi.protocols.messages.action_request import (
            ActionRequest,
            ActionRequestContent,
        )

        content = ActionRequestContent(function="do_it", arguments={"x": 1})
        inst = ActionRequest(content=content, sender="user", recipient="assistant")
        d = inst.to_dict()
        assert d["metadata"]["lion_class"] == ActionRequest.class_name(full=True)
        restored = Element.from_dict(d)
        assert type(restored) is ActionRequest

    def test_action_request_short_name(self):
        from lionagi.protocols.messages.action_request import (
            ActionRequest,
            ActionRequestContent,
        )

        content = ActionRequestContent(function="do_it", arguments={"x": 1})
        inst = ActionRequest(content=content, sender="user", recipient="assistant")
        restored = _short_name_round_trip(inst)
        assert restored.function == "do_it"

    def test_action_response_full_qualified(self):
        from lionagi.protocols.generic.element import Element
        from lionagi.protocols.messages.action_response import (
            ActionResponse,
            ActionResponseContent,
        )

        content = ActionResponseContent(function="do_it", arguments={"x": 1}, output={"ok": True})
        inst = ActionResponse(content=content, sender="assistant", recipient="user")
        d = inst.to_dict()
        assert d["metadata"]["lion_class"] == ActionResponse.class_name(full=True)
        restored = Element.from_dict(d)
        assert type(restored) is ActionResponse

    def test_action_response_short_name(self):
        from lionagi.protocols.messages.action_response import (
            ActionResponse,
            ActionResponseContent,
        )

        content = ActionResponseContent(function="do_it", arguments={"x": 1}, output={"ok": True})
        inst = ActionResponse(content=content, sender="assistant", recipient="user")
        restored = _short_name_round_trip(inst)
        assert restored.output == {"ok": True}


# Saved messages with mixed full and short lion_class entries.
#
# Each saved message loads through Element.from_dict, and a saved history may
# mix the fully qualified and the short lion_class forms. This exercises the
# stack (Element.from_dict -> get_class) the way a real Branch snapshot load does.


class TestSavedMessagesRoundTrip:
    def test_messages_round_trip_with_mixed_lion_class_forms(self):
        from lionagi.protocols.generic.element import Element
        from lionagi.protocols.messages.instruction import Instruction
        from lionagi.protocols.messages.system import System

        system_msg = System(content={"system_message": "be helpful"})
        instruction_msg = Instruction(
            content={"instruction": "hello"}, sender="user", recipient="assistant"
        )

        saved = [message.to_dict() for message in (system_msg, instruction_msg)]

        # Rewrite one entry to the legacy short-name form to prove loading
        # tolerates a mix of fully-qualified and short lion_class values.
        for item in saved:
            if item["metadata"]["lion_class"] == System.class_name(full=True):
                item["metadata"]["lion_class"] = "System"
        assert saved[0]["metadata"]["lion_class"] == "System"

        restored = [Element.from_dict(item) for item in saved]
        types_by_id = {v.id: type(v) for v in restored}
        assert types_by_id[system_msg.id] is System
        assert types_by_id[instruction_msg.id] is Instruction


# What 1.x saved under a module that is gone


@pytest.mark.parametrize(
    ("saved_as", "name"),
    [
        ("lionagi.session.branch.Branch", "Branch"),
        ("lionagi.session.session.Session", "Session"),
        ("Branch", "Branch"),
        ("Session", "Session"),
    ],
)
def test_the_class_of_a_1x_branch_or_session_is_found(saved_as, name):
    import lionagi
    from lionagi._class_registry import get_class

    assert get_class(saved_as) is getattr(lionagi, name)


def test_a_branch_saved_under_its_1x_module_loads():
    from lionagi import Branch
    from lionagi.protocols.generic.element import Element

    branch = Branch(system="be brief", name="kept")
    saved = branch.to_dict()
    saved["metadata"]["lion_class"] = "lionagi.session.branch.Branch"

    loaded = Element.from_dict(saved)

    assert type(loaded) is Branch
    assert (loaded.id, loaded.name) == (branch.id, "kept")
    assert loaded.system.rendered == branch.system.rendered


def test_a_1x_branch_is_found_in_a_process_that_has_loaded_none():
    import os
    import subprocess
    import sys

    code = (
        "import sys\n"
        "from lionagi._class_registry import get_class\n"
        "assert 'lionagi.conversation.branch' not in sys.modules\n"
        "print(get_class('lionagi.session.branch.Branch').__module__)\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", code],
        env=dict(os.environ),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert done.stdout.strip() == "lionagi.conversation.branch", done.stderr
