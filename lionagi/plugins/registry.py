# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""The plugins of the process: which there are, which of them are on, and the function of a tool (ADR-0088)."""

from __future__ import annotations

import hashlib
import sys
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import ModuleType
from typing import Any, ClassVar

from lionagi.ln.types import Enum
from lionagi.settings import SettingsError, user_settings_path
from lionagi.version import __version__

from ._toml import toml_key
from ._user_settings import read_user_settings, user_settings_bytes
from .discovery import DiscoveredPlugin, _users_plugins, discover_plugins
from .manifest import PluginManifest, parse_tool_target
from .trust import TrustState, compute_trust_hashes, trust_state

__all__ = (
    "PluginActivationError",
    "PluginRecord",
    "PluginRegistry",
    "PluginState",
    "PluginToolCollisionError",
)


class PluginState(str, Enum):
    ACTIVE = "active"
    DISABLED = "disabled"
    UNTRUSTED = "untrusted"
    CHANGED = "changed"
    INCOMPATIBLE = "incompatible"
    INVALID = "invalid"


@dataclass
class PluginRecord:
    """A plugin and its state, as ``PluginRegistry.list_plugins`` gives it."""

    name: str
    """The name in the manifest, or that of the directory when the manifest is invalid. A directory of plugins that
    cannot be read has its whole path here."""
    bundle_dir: Path
    manifest_path: Path
    state: PluginState
    manifest: PluginManifest | None = None
    error: str | None = None
    """Why it is not active, where its state does not say so."""
    files: Mapping[str, str | None] = field(default_factory=dict)
    """The sha256 of each file a tool of an active plugin is in, as it was trusted."""


class PluginActivationError(RuntimeError):
    """The file of a plugin's tool changed since it was trusted, or did not run."""

    def __init__(self, plugin_name: str, target: str, message: str) -> None:
        self.plugin_name = plugin_name
        self.target = target
        super().__init__(message)

    def __reduce__(self) -> tuple[Any, ...]:
        return type(self), (self.plugin_name, self.target, str(self)), self.__dict__


class PluginToolCollisionError(RuntimeError):
    """Several plugins that are on declare the tool that is asked for. A model calls a tool by its bare name, so
    nothing says which is meant."""

    def __init__(self, tool_name: str, message: str) -> None:
        self.tool_name = tool_name
        super().__init__(message)

    def __reduce__(self) -> tuple[Any, ...]:
        return type(self), (self.tool_name, str(self)), self.__dict__


def _turned_off(settings: dict[str, Any]) -> set[str]:
    """What is written there and not understood was meant to turn a plugin off, so it is an error, whichever it names:
    `[plugins.a.b]` is a table in that of a plugin `a`, and a plugin `a.b` would stay on."""
    plugins = settings.get("plugins", {})
    off = set()
    for name, table in plugins.items() if isinstance(plugins, dict) else [("<name>", plugins)]:
        on = table.get("enabled", True) if isinstance(table, dict) else None
        if not isinstance(on, bool) or table.keys() - {"enabled"}:
            raise SettingsError(
                f"{_table_of(name)} in the settings file {user_settings_path(check=False)} takes `enabled`, which "
                "is true or false, and nothing else. A name with a dot is written in quotes"
            )
        if not on:
            off.add(name)
    return off


def _table_of(name: str) -> str:
    return f"[{toml_key(('plugins', name))}]"


def _record(found: DiscoveredPlugin, trusted: dict[str, Any], off: set[str]) -> PluginRecord:
    manifest, error, files = found.manifest, found.error, {}
    if manifest is None:
        state = PluginState.INVALID
    elif not manifest.is_compatible(__version__):
        state = PluginState.INCOMPATIBLE
        error = f"requires lionagi {manifest.lionagi!r}, installed {__version__!r}"
    elif manifest.name in off:
        state = PluginState.DISABLED
    else:
        hashes = compute_trust_hashes(found)
        trust = trust_state(hashes, trusted.get(manifest.name))
        if trust is TrustState.TRUSTED:
            state, files = PluginState.ACTIVE, hashes["targets"]
        else:
            state = PluginState(trust.value)
            if trust is TrustState.CHANGED:
                error = "the manifest or the file of a tool is not the one that was trusted under this name"
    return PluginRecord(
        name=manifest.name if manifest else found.dir_name,
        bundle_dir=found.bundle_dir,
        manifest_path=found.manifest_path,
        state=state,
        manifest=manifest,
        error=error,
        files=files,
    )


def _scan(read: bytes | None) -> list[PluginRecord]:
    """The plugins by the settings that were read: they hold for these and for no later ones."""
    found = discover_plugins()
    # where there is no plugin the settings say nothing, and a file that cannot be read is no error
    settings = read_user_settings(read) if any(d.manifest for d in found) else {}
    trusted, off = settings.get("trusted_plugins"), _turned_off(settings)
    records = [_record(d, trusted if isinstance(trusted, dict) else {}, off) for d in found]
    # One name is trusted with one content, so two that are on are copies. The user's own is used: what the file of a
    # tool reads beside it is in no hash, and a project could have put another there. Of others `tool` uses none.
    own, active = _users_plugins(), PluginState.ACTIVE
    users = {r.name for r in records if r.state is active and r.bundle_dir.parent == own}
    return [
        r
        for r in records
        if r.state is not active or r.name not in users or r.bundle_dir.parent == own
    ]


def _module(record: PluginRecord, path: str) -> ModuleType:
    """Runs the file. The bytes that are compared with what was trusted are the bytes that run, so neither
    another reading of the file nor a compiled copy of it comes between."""
    file = record.bundle_dir / path
    source = file.read_bytes()
    if hashlib.sha256(source).hexdigest() != record.files[path]:
        raise PermissionError(f"{path} changed since the plugin was trusted")
    module = ModuleType(f"_lionagi_plugin_{file}@{record.files[path]}")
    module.__file__ = str(file)
    sys.modules[module.__name__] = module
    try:
        exec(compile(source, str(file), "exec"), module.__dict__)  # noqa: S102 - the user trusted it
    except BaseException:
        sys.modules.pop(module.__name__, None)
        raise
    return module


class PluginRegistry:
    """The plugins that were found, for the whole process. They are looked for when they are first asked for, and
    again once the user's settings changed, which say what is trusted and what is off."""

    _records: ClassVar[list[PluginRecord] | None] = None
    _settings: ClassVar[bytes | None] = None
    _modules: ClassVar[dict[tuple[Path, str | None], ModuleType]] = {}
    # a file may ask for plugins while it runs
    _lock: ClassVar[threading.RLock] = threading.RLock()

    @classmethod
    def reset(cls) -> None:
        """Looks for the plugins again at the next question, as after a change of a plugin's files."""
        with cls._lock:
            cls._records = None

    @classmethod
    def list_plugins(cls) -> list[PluginRecord]:
        with cls._lock:
            try:
                # what it holds, for its size and its times may be the same after another program wrote it
                settings = user_settings_bytes(check=False)
            except SettingsError:  # an error where there is a plugin, which the search knows
                settings = None
            if cls._records is None or settings is None or cls._settings != settings:
                cls._records, cls._settings = _scan(settings), settings
            return list(cls._records)

    @classmethod
    def tool(cls, name: str) -> Callable[..., Any] | None:
        """The function of the tool *name* of a plugin that is on, or None where no such plugin declares one.

        A file runs when a tool of it is first asked for, and once: its tools share its module, and go on with
        it when the file changes.
        """
        declared = [
            (record, tool.target)
            for record in cls.list_plugins()
            if record.state is PluginState.ACTIVE and record.manifest
            for tool in record.manifest.capabilities.tools
            if tool.name == name
        ]
        if not declared:
            return None
        if len(declared) > 1:
            which = ", ".join(f"{record.name!r} in {record.bundle_dir}" for record, _ in declared)
            tables = dict.fromkeys(_table_of(record.name) for record, _ in declared)
            if len(tables) > 1:
                todo = f"turn one off with enabled = false under {' or '.join(tables)} in the user settings"
            else:
                todo = f"they are copies, so remove one, or put the one that is meant into {_users_plugins()}"
            raise PluginToolCollisionError(
                name, f"tool {name!r} is declared by several plugins that are on ({which}): {todo}"
            )
        ((record, target),) = declared
        path, attribute = parse_tool_target(target)
        key = (record.bundle_dir / path, record.files[path])
        try:
            with cls._lock:
                module = cls._modules.get(key) or _module(record, path)
                function = getattr(module, attribute)
                # not before: one without the function is run again, as one that failed
                cls._modules[key] = module
                return function
        except Exception as e:
            raise PluginActivationError(
                record.name,
                target,
                f"cannot load {target!r} of plugin {record.name!r} ({record.manifest_path}): {type(e).__name__}: {e}",
            ) from e
