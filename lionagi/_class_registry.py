# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Finds the class that saved data names (docs/internals/support-libs.md)."""

import sys
from types import ModuleType

from lionagi.ln import _utils

__all__ = ("get_class",)

# Where lionagi's own saved classes are. Old data names them without a module, or by one that is gone.
_BUILTIN_MODULES = {
    "Element": "lionagi.protocols.generic.element",
    "Message": "lionagi.protocols.messages.message",
    "RoledMessage": "lionagi.protocols.messages.message",
    "System": "lionagi.protocols.messages.system",
    "Instruction": "lionagi.protocols.messages.instruction",
    "AssistantResponse": "lionagi.protocols.messages.assistant_response",
    "ActionRequest": "lionagi.protocols.messages.action_request",
    "ActionResponse": "lionagi.protocols.messages.action_response",
    "Branch": "lionagi.conversation.branch",
    "Session": "lionagi.conversation.session",
}
# What 1.x saved and 2.0.0 has no class for.
_LEFT = frozenset(("Edge", "Graph", "Node"))

_MALFORMED = "it is not a dotted class path or a class name"
_BARE = "a bare name resolves only to a class of lionagi's own; give its dotted path"
_GONE = (
    "lionagi 2.0.0 has no such class; docs/migration/1.x-to-2.0.0-data.md in its repository "
    "shows how to read a saved one with json"
)
_DOTTED = (
    "a class is found at the top of a module that is imported already, or whose package is allowed with "
    'lionagi.ln.register_type_prefix("mypkg."), the last dot included; if the class has moved, give its current path'
)
# The name comes from saved data and can be of any length.
_SHOWN = 160


def _cut(text: str) -> str:
    if len(text) <= _SHOWN:
        return text
    return f"{text[:_SHOWN]}... [{len(text) - _SHOWN:,} more characters]"


def _quoted(name: str) -> str:
    """The name as an error repeats it. A subclass of `str` is not asked for a repr of its own."""
    return _cut(str.__repr__(name))


def get_class(class_name: str) -> type:
    """The class of that name. A module is imported for it only under an allowed prefix.

    Raises:
        ValueError: There is none, from the error that loading the name gave.
    """
    module_name, dot, name = class_name.rpartition(".")
    unfound = f"Unable to find class {_quoted(class_name)}: "
    if not name or (dot and "" in module_name.split(".")):
        raise ValueError(unfound + _MALFORMED)

    failed: Exception | None = None
    if dot:
        module = sys.modules.get(module_name)
        # Its namespace, not getattr: a `__getattr__` of the module can import others.
        if isinstance(module, ModuleType) and isinstance(cls := vars(module).get(name), type):
            return cls
        try:
            return _utils.load_type_from_string(class_name)
        except Exception as e:  # noqa: BLE001 - the module's own code may raise anything
            failed = e

    if not dot or class_name.startswith("lionagi."):
        if name in _BUILTIN_MODULES:
            try:
                return getattr(_utils.import_module(_BUILTIN_MODULES[name]), name)
            except ImportError as e:
                failed = e
        if name in _LEFT:
            raise ValueError(unfound + _GONE)
    if failed is None:
        raise ValueError(unfound + _BARE)
    why = _cut(str(failed.__cause__ or failed))
    raise ValueError(f"{unfound}{_DOTTED} (loading it failed: {why})") from failed
