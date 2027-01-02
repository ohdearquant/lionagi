# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""The trust of a plugin: a hash of its manifest and of each file it declares, in the user's settings (ADR-0088)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from lionagi.ln.types import Enum

from ._user_settings import locked_user_settings
from .discovery import DiscoveredPlugin

__all__ = (
    "TrustState",
    "build_trust_disclosure",
    "compute_trust_hashes",
    "trust_plugin",
    "trust_state",
)


class TrustState(str, Enum):
    UNTRUSTED = "untrusted"
    TRUSTED = "trusted"
    CHANGED = "changed"


def _sha256_file(path: Path) -> str | None:
    """None where it cannot be read, which no record of a trusted file says."""
    try:
        with open(path, "rb") as file:
            return hashlib.file_digest(file, "sha256").hexdigest()
    except OSError:
        return None


def compute_trust_hashes(discovered: DiscoveredPlugin) -> dict[str, Any]:
    """``{"manifest": <sha256>, "targets": {<path>: <sha256, or None for a file that cannot be read>}}``.

    The manifest is hashed by its values, so a comment in it changes nothing.
    """
    assert discovered.manifest is not None
    values = discovered.manifest.model_dump(mode="json")
    written = json.dumps(values, sort_keys=True, separators=(",", ":"))
    return {
        "manifest": hashlib.sha256(written.encode()).hexdigest(),
        "targets": {
            path: _sha256_file(discovered.bundle_dir / path) for path in discovered.declared_files
        },
    }


def trust_state(hashes: dict[str, Any], recorded: Any) -> TrustState:
    """What ``compute_trust_hashes`` gave, against what the settings have under the plugin's name."""
    if recorded is None:
        return TrustState.UNTRUSTED
    # a file edited by hand may have anything there
    same = isinstance(recorded, dict) and all(recorded.get(k) == v for k, v in hashes.items())
    return TrustState.TRUSTED if same else TrustState.CHANGED


def build_trust_disclosure(discovered: DiscoveredPlugin) -> dict[str, Any]:
    """All that a plugin declares, to be shown before the user is asked to trust it."""
    assert discovered.manifest is not None
    manifest = discovered.manifest
    return {
        "name": manifest.name,
        "version": manifest.version,
        "description": manifest.description,
        "lionagi": manifest.lionagi,
        "tools": [{"name": t.name, "target": t.target} for t in manifest.capabilities.tools],
    }


def trust_plugin(discovered: DiscoveredPlugin) -> dict[str, Any]:
    """Records the manifest and the declared files as they are now, and returns ``build_trust_disclosure``, which
    the caller has shown before.

    Raises ``FileNotFoundError`` for a declared file that cannot be read: there is nothing to trust.
    """
    assert discovered.manifest is not None
    name, hashes = discovered.manifest.name, compute_trust_hashes(discovered)
    missing = sorted(path for path, found in hashes["targets"].items() if found is None)
    if missing:
        raise FileNotFoundError(
            f"cannot trust plugin {name!r}: declared file(s) missing or unreadable: {', '.join(missing)}"
        )
    with locked_user_settings() as settings:
        trusted = settings.get("trusted_plugins")
        settings["trusted_plugins"] = {
            **(trusted if isinstance(trusted, dict) else {}),
            name: hashes,
        }
    return build_trust_disclosure(discovered)
