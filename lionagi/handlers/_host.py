"""Where an application puts a tool of this package: on an actor of the runtime, or on a Branch, which keeps
its tools itself and has its actor run each call (lionagi ADR-0159 D4 and Amendment 6)."""

from __future__ import annotations

import weakref
from collections.abc import Iterable, Mapping
from typing import Any, Protocol

from lionagi.runtime.actor import Actor, Handler

__all__ = ("ToolHost", "register")


class ToolHost(Protocol):
    """What a Branch has for its tools."""

    @property
    def tools(self) -> Mapping[str, Any]: ...

    def register_tools(self, tools: Any, update: bool = False) -> None: ...


# every tool `register` put anywhere: a name is ours to re-point only when it holds one of these, since an
# application's own tool may be built on the same spec class
_OURS: weakref.WeakSet = weakref.WeakSet()


def register(host: Actor | ToolHost, handlers: Iterable[Handler]) -> frozenset[str]:
    """Registers each handler on `host` and returns their names. When another tool there holds one of the
    names, it is refused with ValueError and none is registered."""
    made = {handler.name: handler for handler in handlers}
    held = host.handlers if isinstance(host, Actor) else host.tools
    taken = [name for name in made if name in held and held[name] not in _OURS]
    if taken:
        kind = "actor" if isinstance(host, Actor) else "Branch"
        raise ValueError(
            f"another tool on this {kind} is named {', '.join(map(repr, taken))}; nothing was registered"
        )
    for name, handler in made.items():
        if isinstance(host, Actor):
            _OURS.add(host.register(handler))
        else:
            host.register_tools(handler, update=True)
            _OURS.add(host.tools[name])
    return frozenset(made)
