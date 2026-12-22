"""The tools lionagi ships, turned on by name (lionagi ADR-0157 D9 and Amendment 3).

`builtin` registers on an actor exactly the tools it is given by name and nothing else. There is no
default set and no wildcard, so a tool the model may use is one the application named.
"""

from __future__ import annotations

import os
import weakref
from collections.abc import Iterable

from lionagi.runtime.actor import Actor

from .code import LocalTree, Tree, _as_tree, _handlers
from .shell import bash_handler

__all__ = ("BUILTIN", "builtin")

# the tools over a tree. `builtin` also takes "bash", which is not confined to the tree (see
# lionagi.handlers.shell) and so is left out here: `enable=BUILTIN` never turns a shell on
BUILTIN = ("read", "list_dir", "read_lines", "search", "edit")
_NAMES = (*BUILTIN, "bash")  # every name `builtin` takes

# every handler `builtin` registered, on any actor: a name is ours to re-point only when its handler
# is one of these, since an application's own handler may be built on the same spec class
_OURS: weakref.WeakSet = weakref.WeakSet()


def builtin(
    actor: Actor, tree: Tree | str | os.PathLike[str], *, enable: Iterable[str]
) -> frozenset[str]:
    """Register on `actor` the tools named in `enable`, over `tree`, and return their names.

    `tree` is a directory on this machine (a `LocalTree` of it, nothing outside it) or any `Tree`.
    An empty `enable` registers nothing. A name neither in `BUILTIN` nor `bash`, one another tool
    already holds on `actor`, and `bash` over a `Tree` that is not a `LocalTree`, which has no shell
    on this machine, are refused with ValueError before any tool is registered, so a refusal leaves the actor as it
    was; a single string where the list belongs is refused with TypeError. A second call naming tools
    this one registered re-points them at its `tree`.

    `bash` runs as this process's user and is not confined to the tree: name it only on a host that
    confines it. `BUILTIN` does not hold it.
    """
    if isinstance(enable, str):
        raise TypeError(f"enable takes a list of tool names, not the string {enable!r}")
    names = list(dict.fromkeys(enable))
    unknown = [name for name in names if name not in _NAMES]
    if unknown:
        raise ValueError(
            f"no built-in tool is named {', '.join(map(repr, unknown))}; "
            f"the tools are {', '.join(_NAMES)}"
        )
    if not names:
        return frozenset()
    code = _as_tree(tree)
    if "bash" in names and not isinstance(code, LocalTree):
        raise ValueError(
            "bash runs in a directory on this machine, and this tree is held elsewhere"
        )
    made = _handlers(code)
    if "bash" in names:
        made["bash"] = bash_handler(code.root)
    taken = [
        name
        for name in names
        if (held := actor.handlers.get(name)) is not None and held not in _OURS
    ]
    if taken:
        raise ValueError(
            f"another tool on this actor is named {', '.join(map(repr, taken))}; nothing was registered"
        )
    for name in names:
        _OURS.add(actor.register(made[name]))
    return frozenset(names)
