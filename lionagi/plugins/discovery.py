# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Plugin discovery (stage 1 of the two-stage load): scan ``<dir>/plugins/*/plugin.toml``.

Discovery is data-only — it parses and validates manifests, it never imports
bundle code. Scanning happens the first time any consumer asks the registry
anything (see ``registry.py``); nothing at ``import lionagi`` time touches
this module.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from pathlib import Path

from lionagi._paths import find_lionagi_dirs, is_user_lionagi_dir
from lionagi.libs.path_safety import has_traversal, validate_bare_name
from lionagi.settings import convert_command, user_settings_path

from .manifest import ManifestError, PluginManifest, parse_manifest, parse_tool_target

__all__ = (
    "DiscoveredPlugin",
    "discover_plugins",
)

logger = logging.getLogger(__name__)

_named: set[Path] = set()  # files that are not read and that a warning has named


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
    """Bundle-relative paths the manifest declares (manifest itself + every capability file), for trust hashing."""


def _collect_declared_paths(manifest: PluginManifest) -> list[str]:
    """Every bundle-relative file the manifest declares — the exact set the trust record hashes.

    A tool's file portion comes from ``parse_tool_target``, the same parser
    ``registry.activate_target`` resolves from later, so the file hashed
    here can never diverge from the file imported there.
    """
    paths: list[str] = []
    for tool in manifest.capabilities.tools:
        path_part, _ = parse_tool_target(tool.target, label="tool target")
        paths.append(path_part)
    for matchers in manifest.capabilities.hooks_external.values():
        for matcher in matchers:
            for hook in matcher.hooks:
                if hook.command:
                    paths.append(hook.command[0])
    paths.extend(manifest.capabilities.agents)
    paths.extend(manifest.capabilities.playbooks)
    for provider in manifest.capabilities.providers:
        paths.append(provider.module)
    paths.extend(manifest.capabilities.packs)
    return paths


def _validate_bundle_relative(bundle_dir: Path, rel: str, *, label: str) -> None:
    """Raise ValueError if *rel* is empty, absolute, traversal-bearing, escapes
    *bundle_dir*, or contains ``:`` (reserved as the tool-target/callable
    separator — see ``manifest.parse_tool_target``).
    """
    if not rel or not rel.strip():
        raise ValueError(f"{label} entry is empty")
    if ":" in rel:
        raise ValueError(
            f"{label} entry {rel!r} must not contain ':' "
            "(reserved as the tool-target/callable separator)"
        )
    candidate = Path(rel)
    if candidate.is_absolute():
        raise ValueError(f"{label} entry {rel!r} must be a bundle-relative path, not absolute")
    if has_traversal(candidate):
        raise ValueError(f"{label} entry {rel!r} contains directory traversal ('..')")
    resolved = (bundle_dir / candidate).resolve()
    try:
        resolved.relative_to(bundle_dir.resolve())
    except ValueError as exc:
        raise ValueError(f"{label} entry {rel!r} resolves outside the plugin bundle") from exc


def _validate_agent_profile_names(manifest: PluginManifest) -> None:
    """Every declared agent profile filename must produce a legal profile token.

    ``Path.stem`` only strips the last suffix, so a filename like
    ``research.v2.md`` produces an advertised token
    (``<plugin>/research.v2``) that ``load_agent_profile()``'s
    bare-identifier rule then rejects outright. Caught at discovery instead
    of surfacing as a load-time dead end.
    """
    for rel in manifest.capabilities.agents:
        validate_bare_name(Path(rel).stem, label=f"plugin {manifest.name!r} agent profile name")


def _scan_one(bundle_dir: Path) -> DiscoveredPlugin:
    manifest_path = bundle_dir / "plugin.toml"
    dir_name = bundle_dir.name
    old = manifest_path.with_suffix(".yaml")
    try:
        if old.is_file() and not manifest_path.is_file():
            unread = ManifestError(
                old,
                "a plugin manifest of lionagi 1.x. lionagi 2 reads plugin.toml; write it with: "
                f"{convert_command(old)}",
            )
            if old not in _named:
                _named.add(old)
                logger.warning("%s", unread)
            raise unread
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
        _validate_agent_profile_names(manifest)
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


def _name_unread_settings(lionagi_dir: Path) -> None:
    """Say, once for each file, that a project's settings are not read. lionagi 1.x read them."""
    user_file = user_settings_path(check=False)
    if is_user_lionagi_dir(lionagi_dir) or lionagi_dir.resolve() == user_file.parent.resolve():
        return
    for name in ("settings.yaml", "settings.toml"):
        file = lionagi_dir / name
        if os.path.lexists(file) and file not in _named:
            _named.add(file)
            logger.warning(
                "%s is not read: lionagi 2 takes its settings from %s alone. A plugin is turned off "
                "there, with 'enabled = false' under [plugins.<name>].",
                file,
                user_file,
            )


def discover_plugins() -> list[DiscoveredPlugin]:
    """Scan every ``.lionagi/plugins/*/plugin.toml`` bundle, project dirs first then global.

    A bundle directory without a manifest is silently ignored (it may be a
    work in progress). One with only the ``plugin.yaml`` of lionagi 1.x is returned with an
    ``error`` that names the command to convert it, which a warning also says once. A
    ``plugin.toml`` that fails schema
    validation, or declares a path that escapes its own bundle, is returned
    with ``error`` set and ``manifest`` left ``None`` — never partially
    loaded, and never aborts the rest of the scan.
    """
    discovered: list[DiscoveredPlugin] = []
    for lionagi_dir in find_lionagi_dirs():
        _name_unread_settings(lionagi_dir)
        plugins_root = lionagi_dir / "plugins"
        if not plugins_root.is_dir():
            continue
        for child in sorted(plugins_root.iterdir()):
            if not child.is_dir():
                continue
            if not any((child / name).is_file() for name in ("plugin.toml", "plugin.yaml")):
                continue
            discovered.append(_scan_one(child))
    return discovered
