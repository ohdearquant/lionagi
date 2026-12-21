"""Handlers an application registers on a runtime actor (lionagi ADR-0157 D9 and Amendment 3).

Nothing here is registered by importing it. An application builds a handler and registers it on its
actor, so a tool the model may use is one the application named.
"""

from .function import function_handler

__all__ = ("function_handler",)
