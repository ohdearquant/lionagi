# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from typing import TYPE_CHECKING

from .endpoint import Endpoint
from .registry import EndpointRegistry

if TYPE_CHECKING:
    from .provider_catalog import ProviderCatalog

__all__ = ("match_endpoint",)


def match_endpoint(
    provider: str,
    endpoint: str,
    *,
    openai_compatible: bool = False,
    provider_catalog: ProviderCatalog | None = None,
    _stacklevel: int = 2,
    **kwargs,
) -> Endpoint:
    """Match a provider + endpoint to an Endpoint class via EndpointRegistry.

    An unrecognized ``provider`` raises ``ProviderNotFoundError`` unless
    ``openai_compatible=True`` explicitly authorizes routing it to the
    generic OpenAI-compatible endpoint (or ``base_url=`` is given, which
    authorizes the same fallback with a deprecation warning).

    ``provider_catalog``, when given, is the only source of endpoint declarations: the
    bundled catalog, the registered endpoints and the plugin registry are not consulted, and
    an empty catalog selects nothing. A provider the catalog declares is never routed to the
    generic endpoint: asked for an endpoint that matches none of the endpoints it declares
    (when it declares more than one), it raises ``ProviderNotFoundError`` naming the catalog
    and those endpoints, whatever ``openai_compatible`` or ``base_url`` say. A provider the
    catalog does not declare is rejected with an error naming the catalog, unless
    ``openai_compatible=True`` or ``base_url=`` authorizes the generic endpoint as above.
    Omitting it keeps the default selection, which emits a ``DeprecationWarning`` when it
    selects from the bundled catalog, a runtime registration or a provider plugin: lionagi
    2.0.0 removes that automatic selection. ``_stacklevel`` places that warning: 2 names the
    line that called this function, and a public entry point that calls it passes the depth
    of its own caller.
    """
    return EndpointRegistry.match(
        provider,
        endpoint,
        openai_compatible=openai_compatible,
        provider_catalog=provider_catalog,
        _stacklevel=_stacklevel + 1,
        **kwargs,
    )
