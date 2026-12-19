# SPDX-License-Identifier: Apache-2.0

"""Built-in providers of the hub.

``get_provider_manifest()`` describes every built-in provider as a manifest that
``lionagi.service.connections.compose_provider_catalog`` turns into a catalog::

    from lionagi.service.connections import compose_provider_catalog
    from lionhub.providers import get_provider_manifest

    catalog = compose_provider_catalog(get_provider_manifest())

The name resolves on first use, so importing this package loads neither the manifest nor
the provider catalog module.
"""

from typing import TYPE_CHECKING

__all__ = ("get_provider_manifest",)

if TYPE_CHECKING:
    from .manifest import get_provider_manifest


def __getattr__(name: str):
    if name == "get_provider_manifest":
        from .manifest import get_provider_manifest

        return get_provider_manifest
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
