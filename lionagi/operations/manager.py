"""The old path of ``OperationManager``, which 2.0.0 does not have."""

from typing import Any


def __getattr__(name: str) -> Any:
    if name != "OperationManager":
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from lionagi._removed import warn_removed_name

    from ._manager import OperationManager

    warn_removed_name("operation-manager")
    return OperationManager
