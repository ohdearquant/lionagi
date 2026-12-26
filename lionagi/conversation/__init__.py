"""Branch, Session and iModel over the runtime (ADR-0158).

Each name is loaded when first asked for: a Branch that is only read or loaded loads no runtime.
"""

from typing import TYPE_CHECKING

from lionagi.ln._lazy_init import lazy_import

if TYPE_CHECKING:
    from .branch import Branch
    from .model import iModel
    from .session import Session

__all__ = ("Branch", "Session", "iModel")

_LAZY_MAP = {
    "Branch": ("branch", None),
    "Session": ("session", None),
    "iModel": ("model", None),
}


def __getattr__(name: str) -> object:
    return lazy_import(name, _LAZY_MAP, __name__, globals())
