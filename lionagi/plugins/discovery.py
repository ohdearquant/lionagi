# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Finds the plugins and reads their manifests, and runs nothing of them."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from lionagi.libs.path_safety import contain_and_resolve, has_traversal
from lionagi.settings import user_settings_path

from .manifest import ManifestError, PluginManifest, parse_manifest, parse_tool_target

__all__ = (
    "DiscoveredPlugin",
    "discover_plugins",
)


@dataclass
class DiscoveredPlugin:
    """One ``.lionagi/plugins/<dir_name>/`` bundle found during a scan."""

    dir_name: str
    """The plugin's directory name — used for diagnostics before a manifest is known to parse."""
    bundle_dir: Path
    manifest_path: Path
    manifest: PluginManifest | None = None
    error: str | None = None
    """Set (manifest is None) when the manifest failed to parse or a declared path escaped the bundle."""
    declared_files: tuple[str, ...] = field(default_factory=tuple)
    """Bundle-relative paths the manifest declares (the file of each tool), for trust hashing."""


def _collect_declared_paths(manifest: PluginManifest) -> list[str]:
    """Every bundle-relative file the manifest declares — the exact set the trust record hashes.

    ``parse_tool_target`` splits it here as it does where the file is run, so what is hashed is what runs.
    """
    tools = manifest.capabilities.tools
    return [parse_tool_target(tool.target, label="tool target")[0] for tool in tools]


def _validate_bundle_relative(bundle_dir: Path, rel: str, *, label: str) -> None:
    """Raise ValueError if *rel* is empty, absolute, traversal-bearing or escapes *bundle_dir*."""
    if not rel or not rel.strip():
        raise ValueError(f"{label} entry is empty")
    candidate = Path(rel)
    if candidate.is_absolute():
        raise ValueError(f"{label} entry {rel!r} must be a bundle-relative path, not absolute")
    if has_traversal(candidate):
        raise ValueError(f"{label} entry {rel!r} contains directory traversal ('..')")
    try:
        contain_and_resolve(candidate, bundle_dir)
    except ValueError as exc:
        raise ValueError(f"{label} entry {rel!r} resolves outside the plugin bundle") from exc


def _scan_one(bundle_dir: Path) -> DiscoveredPlugin:
    manifest_path = bundle_dir / "plugin.toml"
    dir_name = bundle_dir.name
    try:
        manifest = parse_manifest(manifest_path)
    except ManifestError as exc:
        return DiscoveredPlugin(
            dir_name=dir_name,
            bundle_dir=bundle_dir,
            manifest_path=manifest_path,
            manifest=None,
            error=str(exc),
        )

    try:
        declared = _collect_declared_paths(manifest)
        for rel in declared:
            _validate_bundle_relative(bundle_dir, rel, label=f"plugin {manifest.name!r} capability")
    except ValueError as exc:
        return DiscoveredPlugin(
            dir_name=dir_name,
            bundle_dir=bundle_dir,
            manifest_path=manifest_path,
            manifest=None,
            error=str(exc),
        )

    return DiscoveredPlugin(
        dir_name=dir_name,
        bundle_dir=bundle_dir,
        manifest_path=manifest_path,
        manifest=manifest,
        declared_files=tuple(declared),
    )


def _users_plugins() -> Path:
    return user_settings_path(check=False).parent / "plugins"


def _plugin_dirs() -> list[Path]:
    """``.lionagi/plugins`` of the working directory and of each one above it, and at the end that of the user. Each
    once, by whatever name it is reached."""
    cwd = Path.cwd()
    places = [parent / ".lionagi/plugins" for parent in (cwd, *cwd.parents)]
    found: dict[Path, Path] = {}
    for plugins in (*places, _users_plugins()):
        if plugins.is_dir():
            # the user's is the last, by the name it has as the user's, where it is one of the others too
            found.pop(plugins.resolve(), None)
            found[plugins.resolve()] = plugins
    return list(found.values())


def discover_plugins() -> list[DiscoveredPlugin]:
    """Each directory with a ``plugin.toml`` among the plugins of a project and of the user, the nearest first.

    One whose manifest is not valid has its ``error`` and no ``manifest``, and the others are read.
    """
    discovered: list[DiscoveredPlugin] = []
    for plugins_root in _plugin_dirs():
        for child in sorted(plugins_root.iterdir()):
            if (child / "plugin.toml").is_file():
                discovered.append(_scan_one(child))
    return discovered
