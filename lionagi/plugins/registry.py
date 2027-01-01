# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""The plugin registry: combines discovery + trust + settings into one
snapshot. Two-stage laziness (scan-only, then per-call revalidated
activation); nothing runs at ``import lionagi`` time. See docs/internals/runtime.md.
"""

from __future__ import annotations

import hashlib
import sys
import threading
import types
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, ClassVar

from lionagi.ln.types import Enum
from lionagi.version import __version__ as _lionagi_version

from ._user_settings import read_user_settings
from .discovery import DiscoveredPlugin, _scan_one, discover_plugins
from .manifest import PluginManifest, parse_tool_target
from .trust import TrustState
from .trust import read_trusted_plugins as _read_trusted_plugins
from .trust import trust_state as _trust_state

__all__ = (
    "PluginActivationError",
    "PluginRecord",
    "PluginRegistry",
    "PluginState",
    "PluginToolCollisionError",
    "ToolTarget",
)


class PluginState(str, Enum):
    ACTIVE = "active"
    DISABLED = "disabled"
    UNTRUSTED = "untrusted"
    CHANGED = "changed"
    INCOMPATIBLE = "incompatible"
    # Extensions beyond the core lifecycle vocabulary, so a broken/colliding
    # bundle stays visible in `PluginRegistry.list_plugins` instead of vanishing silently.
    INVALID = "invalid"
    COLLISION = "collision"


@dataclass
class PluginRecord:
    """One plugin's resolved state, as ``PluginRegistry.list_plugins`` gives it."""

    name: str
    """Manifest `name` (the namespace), or the directory name when the manifest is invalid."""
    dir_name: str
    bundle_dir: Path
    manifest_path: Path
    version: str | None
    state: PluginState
    enabled: bool
    manifest: PluginManifest | None = None
    error: str | None = None
    declared_files: tuple[str, ...] = ()
    """Bundle-relative paths the manifest declares — carried through so a capability
    chokepoint can recompute trust fresh without re-running discovery."""


_CauseDetail = tuple[type[Exception], str]


class PluginActivationError(RuntimeError):
    """Stage-2 activation failure: names the plugin and manifest path, not a bare ImportError."""

    def __init__(
        self, plugin_name: str, target: str, message: str, cause_detail: _CauseDetail | None = None
    ) -> None:
        self._cause_detail = cause_detail
        self.plugin_name = plugin_name
        self.target = target
        super().__init__(message)


@dataclass
class ToolTarget:
    """A plugin-declared tool resolved for a consumer (e.g. ``ActionManager``):
    which plugin owns it, and its ``target`` string for ``activate_target``."""

    plugin_name: str
    target: str


@dataclass(frozen=True, slots=True, repr=False)
class _VerifiedTarget:
    plugin: DiscoveredPlugin
    module_path: str
    attr: str
    source_bytes: bytes
    source_hash: str


class PluginToolCollisionError(RuntimeError):
    """ADR-0088 D6: two enabled plugins declare the same non-namespaced tool
    name (called bare, no namespace to disambiguate) — a hard error, not a shadow."""

    def __init__(self, tool_name: str, message: str) -> None:
        self.tool_name = tool_name
        super().__init__(message)


def _enabled_flag(name: str, settings: dict[str, Any]) -> bool:
    plugins_block = settings.get("plugins", {})
    if not isinstance(plugins_block, dict):
        return True
    entry = plugins_block.get(name, {})
    if not isinstance(entry, dict):
        return True
    return bool(entry.get("enabled", True))


def _is_live_active(manifest: PluginManifest) -> bool:
    """Compatible + enabled, read fresh from settings — never from a cached ``PluginRecord``."""
    return manifest.is_compatible(_lionagi_version) and _enabled_flag(
        manifest.name, read_user_settings()
    )


def _tool_names(manifest: PluginManifest) -> list[str]:
    return [t.name for t in manifest.capabilities.tools]


def _tool_owners(plugins: Iterable[DiscoveredPlugin | PluginRecord]) -> dict[str, list[str]]:
    """The plugins that declare each tool; a plugin that declares one twice is there twice."""
    owners: dict[str, list[str]] = {}
    for plugin in plugins:
        assert plugin.manifest is not None
        for tool_name in _tool_names(plugin.manifest):
            owners.setdefault(tool_name, []).append(plugin.manifest.name)
    return owners


def _shared_tool(tool_name: str, plugins: list[str]) -> str:
    return (
        f"tool {tool_name!r} is declared by multiple enabled plugins "
        f"({', '.join(plugins)}) — disable one with plugins.<name>.enabled: false in the user settings"
    )


def _build_snapshot() -> list[PluginRecord]:
    records: list[PluginRecord] = []

    def add(
        d: DiscoveredPlugin, state: PluginState, error: str | None = None, *, enabled: bool = True
    ) -> None:
        records.append(
            PluginRecord(
                name=d.manifest.name if d.manifest else d.dir_name,
                dir_name=d.dir_name,
                bundle_dir=d.bundle_dir,
                manifest_path=d.manifest_path,
                version=d.manifest.version if d.manifest else None,
                state=state,
                enabled=enabled,
                manifest=d.manifest,
                error=error,
                declared_files=d.declared_files,
            )
        )

    by_name: dict[str, list[DiscoveredPlugin]] = {}
    for d in discover_plugins():
        if d.manifest is None:
            add(d, PluginState.INVALID, d.error, enabled=False)
        else:
            by_name.setdefault(d.manifest.name, []).append(d)
    if not by_name:
        return records  # and the settings file is not read: it says nothing about these
    settings = read_user_settings()

    candidates: dict[str, DiscoveredPlugin] = {}  # what nothing but a tool of the same name stops
    for name, group in by_name.items():
        enabled = _enabled_flag(name, settings)
        if len(group) > 1:  # nothing else about them is well-defined until this is resolved
            dirs = ", ".join(str(d.bundle_dir) for d in group)
            for d in group:
                msg = f"plugin name {name!r} declared by multiple bundles: {dirs}"
                add(d, PluginState.COLLISION, msg, enabled=enabled)
            continue
        (d,) = group
        assert d.manifest is not None
        if not d.manifest.is_compatible(_lionagi_version):
            msg = f"requires lionagi {d.manifest.lionagi!r}, installed {_lionagi_version!r}"
            add(d, PluginState.INCOMPATIBLE, msg, enabled=enabled)
        elif not enabled:
            add(d, PluginState.DISABLED, enabled=False)
        elif (trust := _trust_state(d)) is TrustState.UNTRUSTED:
            add(d, PluginState.UNTRUSTED)
        elif trust is TrustState.CHANGED:
            msg = "manifest or a declared capability file changed since trust was recorded"
            add(d, PluginState.CHANGED, msg)
        else:
            candidates[name] = d

    # A tool is called by its bare name, so two that share one are refused. Agents and playbooks
    # are asked for as `<plugin>/<name>` and may share theirs.
    collided: dict[str, str] = {}
    for tool_name, owners in _tool_owners(candidates.values()).items():
        if len(owners) > 1:
            msg = (
                f"capability {tool_name!r} on surface 'tools' declared by "
                f"multiple enabled plugins: {', '.join(owners)}"
            )
            collided.update(dict.fromkeys(owners, msg))
    for name, d in candidates.items():
        if name in collided:
            add(d, PluginState.COLLISION, collided[name])
        else:
            add(d, PluginState.ACTIVE)
    return records


def _rescan(record: PluginRecord) -> DiscoveredPlugin | None:
    """Re-scan *record*'s bundle directory fresh, re-reading and re-parsing
    ``plugin.toml`` itself rather than the cached ``record.manifest``.
    Returns ``None`` if the manifest no longer parses. See docs/internals/runtime.md.
    """
    fresh = _scan_one(record.bundle_dir)
    return fresh if fresh.manifest is not None else None


def _fresh_active_plugins(
    records: list[PluginRecord],
) -> tuple[dict[str, DiscoveredPlugin], dict[str, list[str]]]:
    """Rebuild live eligibility and tool ownership from freshly scanned
    manifests; process-cached records are only bundle-directory candidates.
    """
    by_name: dict[str, list[DiscoveredPlugin]] = {}
    for record in records:
        if (fresh := _rescan(record)) is not None:
            assert fresh.manifest is not None
            by_name.setdefault(fresh.manifest.name, []).append(fresh)

    candidates: dict[str, DiscoveredPlugin] = {}
    for name, group in by_name.items():
        fresh = group[0]
        assert fresh.manifest is not None
        if (
            len(group) == 1
            and _is_live_active(fresh.manifest)
            and _trust_state(fresh) is TrustState.TRUSTED
        ):
            candidates[name] = fresh

    tool_owners = _tool_owners(candidates.values())
    collided = {name for owners in tool_owners.values() if len(owners) > 1 for name in owners}
    return {name: d for name, d in candidates.items() if name not in collided}, tool_owners


def _read_and_verify_target_bytes(
    *, bundle_dir: Path, module_path: str, plugin_name: str
) -> tuple[bytes, str]:
    """Read the activation target's bytes exactly once, verify against the
    trust hash, and return those same bytes to compile/exec with their hash —
    the single read closes a TOCTOU window a hash-then-reopen sequence would
    leave open.
    """
    file_path = bundle_dir / module_path
    try:
        source_bytes = file_path.read_bytes()
    except OSError as exc:
        raise FileNotFoundError(f"target file not found: {file_path}") from exc

    trusted_entry = _read_trusted_plugins().get(plugin_name)
    targets = trusted_entry.get("targets", {}) if isinstance(trusted_entry, dict) else {}
    recorded_hash = targets.get(module_path)
    current_hash = hashlib.sha256(source_bytes).hexdigest()
    if recorded_hash is None or recorded_hash != current_hash:
        raise PermissionError(
            f"{module_path!r} content does not match the trusted hash recorded for "
            f"plugin {plugin_name!r} — trust it again with lionagi.plugins.trust_plugin"
        )
    return source_bytes, current_hash


def _exec_bundle_module(source: bytes, *, file_path: Path, module_key: str) -> Any:
    """Compile and exec pre-read *source* bytes into a fresh module. Takes
    bytes, not a path (preserves the single-read guarantee), and compiles
    directly rather than through importlib's mtime-cached ``.pyc`` path.
    See docs/internals/runtime.md.
    """
    module = types.ModuleType(module_key)
    module.__file__ = str(file_path)
    sys.modules[module_key] = module
    try:
        code = compile(source, str(file_path), "exec")
        exec(code, module.__dict__)  # noqa: S102 — the bundle content this trust model is built to gate
    except BaseException:
        sys.modules.pop(module_key, None)
        raise
    return module


class PluginRegistry:
    """Process-cached plugin inventory. Discovery runs on first access, never at import time."""

    _snapshot: ClassVar[list[PluginRecord] | None] = None
    _lock: ClassVar[threading.Lock] = threading.Lock()
    # Monotonic counter bumped every time _snapshot is (re)built. id()-based
    # tokens are reusable once the prior snapshot list is garbage-collected,
    # so a rebuilt snapshot could get the SAME id() as an earlier one a
    # caller had cached -- making a stale entry look current and skipping
    # the post-reset trust/enablement/peer-collision recheck. A counter that
    # only ever increases cannot repeat.
    _generation: ClassVar[int] = 0
    # Keyed by (plugin_name, target, content_hash) so re-trusted content is
    # structurally a cache miss, not dependent on prior eviction.
    _activation_cache: ClassVar[dict[tuple[str, str, str], Any]] = {}
    _activation_errors: ClassVar[dict[tuple[str, str, str], tuple[str, _CauseDetail]]] = {}

    @classmethod
    def _ensure_loaded(cls) -> list[PluginRecord]:
        if cls._snapshot is not None:
            return cls._snapshot
        with cls._lock:
            if cls._snapshot is None:
                cls._snapshot = _build_snapshot()
                cls._generation += 1
            return cls._snapshot

    @classmethod
    def reset(cls) -> None:
        """Drop the cached scan and activation cache. For tests and CLI invocations that want a fresh read."""
        with cls._lock:
            cls._snapshot = None
            cls._activation_cache = {}
            cls._activation_errors = {}

    @classmethod
    def snapshot_generation(cls) -> int:
        """Cheap process-lifetime token for the cached plugin scan: identical
        across calls until ``reset()`` forces a rebuild, then strictly
        increases. Lets a caller cheaply detect "nothing reset since" without
        repeating the scan; never a substitute for ``activate_target()``'s
        full per-target recheck whenever this token *does* change. A
        monotonic counter, not ``id()`` of the snapshot list, so it can never
        repeat even after ``id()`` recycling across many resets.
        """
        cls._ensure_loaded()
        return cls._generation

    @classmethod
    def list_plugins(cls) -> list[PluginRecord]:
        return list(cls._ensure_loaded())

    @classmethod
    def get(cls, name: str) -> PluginRecord | None:
        for record in cls._ensure_loaded():
            if record.name == name:
                return record
        return None

    @classmethod
    def active_agent_profile_files(cls) -> dict[str, tuple[str, Path]]:
        """``<plugin>/<name>`` -> (plugin name, absolute profile path), for
        every ACTIVE plugin.
        """
        out: dict[str, tuple[str, Path]] = {}
        active, _ = _fresh_active_plugins(cls._ensure_loaded())
        for plugin_name, fresh in active.items():
            assert fresh.manifest is not None
            for rel in fresh.manifest.capabilities.agents:
                stem = Path(rel).stem
                out[f"{plugin_name}/{stem}"] = (plugin_name, fresh.bundle_dir / rel)
        return out

    @classmethod
    def active_playbook_files(cls) -> dict[str, tuple[str, Path]]:
        """``<plugin>/<name>`` -> (plugin name, absolute playbook path), for
        every ACTIVE plugin.
        """
        out: dict[str, tuple[str, Path]] = {}
        active, _ = _fresh_active_plugins(cls._ensure_loaded())
        for plugin_name, fresh in active.items():
            assert fresh.manifest is not None
            for rel in fresh.manifest.capabilities.playbooks:
                stem = Path(rel).stem.removesuffix(".playbook")
                out[f"{plugin_name}/{stem}"] = (plugin_name, fresh.bundle_dir / rel)
        return out

    @classmethod
    def resolve_tool_target(cls, tool_name: str) -> ToolTarget | None:
        """ADR-0088 D3: ``ActionManager`` tool-name-resolution miss. Returns
        the target when exactly one live-eligible plugin declares *tool_name*,
        ``None`` on a true miss, raises ``PluginToolCollisionError`` on >1 (D6).
        """
        active, tool_owners = _fresh_active_plugins(cls._ensure_loaded())
        owners = tool_owners.get(tool_name, [])
        plugins = list(dict.fromkeys(owners))
        if len(plugins) > 1:
            raise PluginToolCollisionError(tool_name, _shared_tool(tool_name, plugins))
        if len(owners) != 1 or owners[0] not in active:
            return None
        manifest = active[owners[0]].manifest
        assert manifest is not None
        target = next(t.target for t in manifest.capabilities.tools if t.name == tool_name)
        return ToolTarget(plugin_name=owners[0], target=target)

    @classmethod
    def _verified_target(cls, plugin_name: str, target: str) -> _VerifiedTarget:
        def refused(msg: str) -> PluginActivationError:
            return PluginActivationError(plugin_name, target, msg)

        not_active = f"plugin {plugin_name!r} is not active (no such plugin, or untrusted/disabled/incompatible)"
        not_trusted = (
            f"plugin {plugin_name!r} is no longer trusted (the manifest or a "
            f"declared file changed since the cached scan) — trust it again with lionagi.plugins.trust_plugin, "
            "or call PluginRegistry.reset() to read it afresh"
        )
        records = cls._ensure_loaded()
        named = [record for record in records if record.name == plugin_name]
        if len(named) != 1:
            raise refused(not_active)
        fresh = _rescan(named[0])
        if fresh is None:
            raise refused(not_trusted)
        manifest = fresh.manifest
        assert manifest is not None
        if not _is_live_active(manifest):
            raise refused(not_active)
        if manifest.name != plugin_name or _trust_state(fresh) is not TrustState.TRUSTED:
            raise refused(not_trusted)
        tool_names = _tool_names(manifest)
        if len(tool_names) != len(set(tool_names)):
            raise refused(not_active)

        # ADR-0088 D6: a tool name shared with another live-eligible plugin is a
        # hard error, not a shadow. Only the requested plugin is rescanned above;
        # other plugins' tool ownership comes from their cached manifests, but
        # enabled/compatible is still re-derived live (via _is_live_active) so
        # disabling the other plugin resolves the collision without a reset().
        others = _tool_owners(
            other
            for other in records
            if other.name != plugin_name
            and other.state in (PluginState.ACTIVE, PluginState.COLLISION)
            and other.manifest is not None
            and _is_live_active(other.manifest)
        )
        for tool_name in tool_names:
            if tool_name in others:
                owners = list(dict.fromkeys(others[tool_name]))
                raise refused(_shared_tool(tool_name, [plugin_name, *owners]))

        if any(target == provider.module for provider in manifest.capabilities.providers):
            raise refused(
                f"{target!r} of plugin {plugin_name!r} declares a provider, and lionagi 2 takes none from "
                "a plugin: give the Branch a backend as its chat_model"
            )
        if all(target != tool.target for tool in manifest.capabilities.tools):
            raise refused(
                f"target {target!r} is not declared by plugin {plugin_name!r}'s manifest "
                "(only tool targets can be activated)"
            )

        module_path, attr = parse_tool_target(target)
        try:
            source_bytes, source_hash = _read_and_verify_target_bytes(
                bundle_dir=fresh.bundle_dir, module_path=module_path, plugin_name=plugin_name
            )
        except (FileNotFoundError, PermissionError) as exc:
            raise refused(
                f"failed to activate {target!r} from plugin {plugin_name!r} ({fresh.manifest_path}): {exc}"
            ) from exc

        return _VerifiedTarget(
            plugin=fresh,
            module_path=module_path,
            attr=attr,
            source_bytes=source_bytes,
            source_hash=source_hash,
        )

    @classmethod
    def activate_target(cls, plugin_name: str, target: str) -> Any:
        """Stage 2: resolve a bundle-relative ``path.py:callable``
        reference. Eligibility and trust are revalidated
        fresh on every call by rescanning only the requested plugin; the
        cached snapshot supplies its bundle-directory candidate, not a trust
        verdict. See docs/internals/runtime.md for the single-read and
        cache-key contract.
        """
        verified = cls._verified_target(plugin_name, target)
        cache_key = (plugin_name, target, verified.source_hash)
        if cache_key in cls._activation_errors:
            raise PluginActivationError(plugin_name, target, *cls._activation_errors[cache_key])
        if cache_key in cls._activation_cache:
            return cls._activation_cache[cache_key]

        try:
            module = _exec_bundle_module(
                verified.source_bytes,
                file_path=verified.plugin.bundle_dir / verified.module_path,
                module_key=f"_lionagi_plugin_{plugin_name}__{verified.module_path.replace('/', '_')}",
            )
            result = getattr(module, verified.attr)
        except Exception as exc:
            detail = str(exc)
            msg = f"failed to activate {target!r} from plugin {plugin_name!r} ({verified.plugin.manifest_path}): {detail}"
            # Retain the diagnostic without keeping the plugin exception's traceback and locals.
            failure = (msg, (type(exc), detail))
            cls._activation_errors[cache_key] = failure
            raise PluginActivationError(plugin_name, target, *failure) from exc

        cls._activation_cache[cache_key] = result
        return result
