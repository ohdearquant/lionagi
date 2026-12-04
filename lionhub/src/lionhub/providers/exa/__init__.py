# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

from lionagi.ln._lazy_init import _bind_lazy_exports
from lionagi.ln._lazy_init import lazy_import as lazy_import

_LAZY_MAP: dict[str, tuple[str, str | None]] = {
    "ExaContentsEndpoint": ("contents", None),
    "ExaContentsRequest": ("contents", None),
    "ExaFindSimilarEndpoint": ("find_similar", None),
    "ExaFindSimilarRequest": ("find_similar", None),
    "ExaSearchEndpoint": ("search", None),
    "ExaSearchRequest": ("search", None),
}

__getattr__, __dir__, __all__ = _bind_lazy_exports(globals())
