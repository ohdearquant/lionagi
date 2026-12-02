# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

from lionagi.ln._lazy_init import _bind_lazy_exports
from lionagi.ln._lazy_init import lazy_import as lazy_import

_LAZY_MAP: dict[str, tuple[str, str | None]] = {
    "PiCLIEndpoint": ("cli", None),
    "PiChunk": ("cli", None),
    "PiCodeRequest": ("cli", None),
    "PiSession": ("cli", None),
    "stream_pi_cli": ("cli", None),
}

__getattr__, __dir__, __all__ = _bind_lazy_exports(globals())
