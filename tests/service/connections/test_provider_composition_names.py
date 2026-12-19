# SPDX-License-Identifier: Apache-2.0

"""The public names that compose a provider catalog resolve lazily.

``lionagi.service.connections.compose_provider_catalog`` and
``lionhub.providers.get_provider_manifest`` are the two names a caller needs to build the
built-in catalog. Importing either package must load neither the catalog module nor the
manifest until the name is read, and the core name must work with the hub not installed.
Each check runs in a fresh interpreter, because this process has already imported both.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

from tests._core_imports import ROOT

_CATALOG = "lionagi.service.connections.provider_catalog"
_MANIFEST = "lionhub.providers.manifest"

# Installed first in a child that must run without the hub: any import of the hub root or
# of a module below it fails the way a missing distribution does.
_HUB_BLOCKED = """
import importlib.abc


class _HubBlocker(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname == "lionhub" or fullname.startswith("lionhub."):
            raise ModuleNotFoundError(f"No module named {fullname!r}", name=fullname)
        return None


sys.meta_path.insert(0, _HubBlocker())
"""

_PRELUDE = """
import json
import sys

sys.path[:0] = sys.argv[1:]
"""


def _run_child(body: str, tmp_path: Path, *, hub_blocked: bool = False) -> dict[str, Any]:
    """Run ``body`` in a fresh interpreter and return the JSON object it printed last."""
    code = _PRELUDE + (_HUB_BLOCKED if hub_blocked else "") + body
    env = {k: v for k, v in os.environ.items() if k != "LIONAGI_CHAT_PROVIDER"}
    env["HOME"] = str(tmp_path)
    env["USERPROFILE"] = str(tmp_path)
    paths = [str(ROOT)] if hub_blocked else [str(ROOT), str(ROOT / "lionhub" / "src")]
    proc = subprocess.run(  # noqa: S603 -- this interpreter, a fixed script
        [sys.executable, "-c", code, *paths],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_core_package_loads_the_catalog_module_only_when_the_name_is_read(tmp_path):
    report = _run_child(
        f"""
import lionagi.service.connections as connections

before = {{name: name in sys.modules for name in ({_CATALOG!r}, {_MANIFEST!r})}}
function = connections.compose_provider_catalog
after = {{name: name in sys.modules for name in ({_CATALOG!r}, {_MANIFEST!r})}}
from lionagi.service.connections import compose_provider_catalog
from lionagi.service.connections.provider_catalog import compose_provider_catalog as defined

print(json.dumps({{
    "before": before,
    "after": after,
    "same": function is defined and compose_provider_catalog is defined,
    "listed": "compose_provider_catalog" in connections.__all__,
}}))
""",
        tmp_path,
    )
    assert report["before"] == {_CATALOG: False, _MANIFEST: False}
    assert report["after"] == {_CATALOG: True, _MANIFEST: False}
    assert report["same"] is True
    assert report["listed"] is True


def test_hub_package_loads_the_manifest_only_when_the_name_is_read(tmp_path):
    report = _run_child(
        f"""
import lionhub.providers as providers

before = {{name: name in sys.modules for name in ({_CATALOG!r}, {_MANIFEST!r})}}
function = providers.get_provider_manifest
after = {{name: name in sys.modules for name in ({_MANIFEST!r},)}}
from lionhub.providers import get_provider_manifest
from lionhub.providers.manifest import get_provider_manifest as defined

print(json.dumps({{
    "before": before,
    "after": after,
    "same": function is defined and get_provider_manifest is defined,
    "listed": list(providers.__all__),
}}))
""",
        tmp_path,
    )
    assert report["before"] == {_CATALOG: False, _MANIFEST: False}
    assert report["after"] == {_MANIFEST: True}
    assert report["same"] is True
    assert report["listed"] == ["get_provider_manifest"]


def test_core_name_works_with_the_hub_not_installed(tmp_path):
    report = _run_child(
        """
from lionagi.service.connections import compose_provider_catalog

catalog = compose_provider_catalog([], source="empty")
print(json.dumps({
    "providers": len(catalog.providers),
    "hub_modules": sorted(
        name for name in sys.modules if name == "lionhub" or name.startswith("lionhub.")
    ),
}))
""",
        tmp_path,
        hub_blocked=True,
    )
    assert report == {"providers": 0, "hub_modules": []}


def test_the_two_public_names_build_the_built_in_catalog(tmp_path):
    report = _run_child(
        """
from lionagi.service.connections import compose_provider_catalog
from lionagi.service.connections.provider_catalog import ProviderCatalog
from lionhub.providers import get_provider_manifest

catalog = compose_provider_catalog(get_provider_manifest())
print(json.dumps({
    "is_catalog": isinstance(catalog, ProviderCatalog),
    "providers": [fragment.key for fragment in catalog.providers],
}))
""",
        tmp_path,
    )
    assert report["is_catalog"] is True
    assert "openai" in report["providers"]


def test_other_names_are_still_missing(tmp_path):
    report = _run_child(
        """
import lionagi.service.connections as connections
import lionhub.providers as providers

missing = []
for module in (connections, providers):
    try:
        getattr(module, "no_such_name")
    except AttributeError as exc:
        missing.append(str(exc))
print(json.dumps({"missing": missing}))
""",
        tmp_path,
    )
    assert report["missing"] == [
        "module 'lionagi.service.connections' has no attribute 'no_such_name'",
        "module 'lionhub.providers' has no attribute 'no_such_name'",
    ]
