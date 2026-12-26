"""Handlers an application registers on a runtime actor or a Branch (lionagi ADR-0157 D9 and Amendment 3).

Nothing here is registered by importing it. An application builds a handler, or names a built-in
tool, and registers it there, so a tool the model may use is one the application named.
"""

from .builtin import BUILTIN, builtin
from .code import LocalTree, Tree
from .function import function_handler
from .web import (
    Brave,
    Exa,
    Firecrawl,
    Jina,
    Perplexity,
    SearchProvider,
    SearXNG,
    Tavily,
    WebError,
    web,
)

__all__ = (
    "BUILTIN",
    "Brave",
    "Exa",
    "Firecrawl",
    "Jina",
    "LocalTree",
    "Perplexity",
    "SearXNG",
    "SearchProvider",
    "Tavily",
    "Tree",
    "WebError",
    "builtin",
    "function_handler",
    "web",
)
