# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Name lookup and local-file warnings for an already selected active plugin catalog."""

from pathlib import Path

_PluginFiles = dict[str, tuple[str, Path]]


def _resolve_plugin_file(name: str, files: _PluginFiles) -> Path | None:
    """A qualified token selects one entry; a bare name must have a single match."""
    if "/" in name:
        entry = files.get(name)
        return entry[1] if entry is not None else None

    matches = [path for token, (_plugin, path) in files.items() if token.endswith(f"/{name}")]
    return matches[0] if len(matches) == 1 else None


def _warn_if_shadowing_plugin_file(name: str, files: _PluginFiles, kind: str) -> None:
    owners = sorted({token.split("/", 1)[0] for token in files if token.endswith(f"/{name}")})
    if owners:
        from lionhub.orchestration.console import warn

        warn(
            f"{kind} {name!r} is also declared by plugin(s) {', '.join(owners)}; "
            f"using the local file (load the plugin's version with '<plugin>/{name}')."
        )
