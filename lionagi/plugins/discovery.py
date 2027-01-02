# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Finds the plugins and reads their manifests, and runs nothing of them."""

from __future__ import annotations

import os
import stat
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
    """The plugin's directory name — used for diagnostics before a manifest is known to parse. Of a directory of
    plugins that cannot be read it is the whole path, and not ``plugins``, which a plugin may be called."""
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


def _is_file(entry: os.DirEntry) -> bool:
    """Whether it is a file by what the directory says of it, where its path may not be open to the process. One
    whose kind is not told is looked into as a plugin is."""
    try:
        return entry.is_file(follow_symlinks=False)
    except OSError:
        return False


def _may_be_a_plugin(directory: Path) -> bool:
    """Whether it has a manifest, or may have one: what cannot be looked into is told of as it is read."""
    try:
        return stat.S_ISREG((directory / "plugin.toml").stat().st_mode)
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        return True


def discover_plugins() -> list[DiscoveredPlugin]:
    """Each directory with a ``plugin.toml`` among the plugins of a project and of the user, the nearest first.

    One whose manifest is not valid has its ``error`` and no ``manifest``, and the others are read. So has a
    directory of plugins that cannot be read. One that is reached by several names is there once.
    """
    cwd = Path.cwd()
    places = [parent / ".lionagi/plugins" for parent in (cwd, *cwd.parents)]
    users = _users_plugins()
    found: dict[str, Path] = {}
    closed: dict[str, DiscoveredPlugin] = {}
    for plugins in (*places, users):
        names: list[str] = []  # those told before an error are looked at too
        try:
            with os.scandir(plugins) as entries:
                names.extend(e.name for e in entries if not _is_file(e))
        except (FileNotFoundError, NotADirectoryError):
            pass
        except OSError as exc:
            closed[os.path.realpath(plugins)] = DiscoveredPlugin(
                dir_name=str(plugins),
                bundle_dir=plugins,
                manifest_path=plugins / "plugin.toml",
                error=f"cannot read the plugins in {plugins}: {exc}",
            )
        for name in sorted(names):
            bundle = plugins / name
            if _may_be_a_plugin(bundle):
                at = os.path.realpath(bundle)
                # the user's are the last, by the name they have as the user's, where they are a project's too
                if plugins is users:
                    found.pop(at, None)
                found.setdefault(at, bundle)
    return [*map(_scan_one, found.values()), *closed.values()]
