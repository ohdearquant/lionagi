"""Branch, Session and iModel over the runtime (ADR-0158).

Each name is loaded when first asked for: a Branch that is only read or loaded loads no runtime.
"""

from typing import TYPE_CHECKING

from lionagi.ln._lazy_init import lazy_import

if TYPE_CHECKING:
    from ._chat import AnswerPart
    from ._mcp import MCPTools, load_mcp_tools
    from ._operation import LoopBreak, LoopControl, LoopDirective
    from ._turns import ToolCall, Turn
    from .branch import Branch
    from .model import iModel
    from .session import Session

__all__ = (
    "AnswerPart",
    "Branch",
    "LoopBreak",
    "LoopControl",
    "LoopDirective",
    "MCPTools",
    "Session",
    "ToolCall",
    "Turn",
    "iModel",
    "load_mcp_tools",
)

_LAZY_MAP = {
    "AnswerPart": ("_chat", None),
    "Branch": ("branch", None),
    "LoopBreak": ("_operation", None),
    "LoopControl": ("_operation", None),
    "LoopDirective": ("_operation", None),
    "MCPTools": ("_mcp", None),
    "Session": ("session", None),
    "ToolCall": ("_turns", None),
    "Turn": ("_turns", None),
    "iModel": ("model", None),
    "load_mcp_tools": ("_mcp", None),
}


def __getattr__(name: str) -> object:
    return lazy_import(name, _LAZY_MAP, __name__, globals())
