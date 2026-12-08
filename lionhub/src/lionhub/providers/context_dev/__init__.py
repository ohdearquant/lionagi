# SPDX-License-Identifier: Apache-2.0

from lionagi.ln._lazy_init import _bind_lazy_exports
from lionagi.ln._lazy_init import lazy_import as lazy_import

_LAZY_MAP: dict[str, tuple[str, str | None]] = {
    "ContextHighlightsOptions": ("search", None),
    "ContextSearchEndpoint": ("search", None),
    "ContextSearchRequest": ("search", None),
}

__getattr__, __dir__, __all__ = _bind_lazy_exports(globals())
