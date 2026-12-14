# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Binary identity and file replacement shared by the provider probes."""

import json
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any


def _record_dir(provider: str, kind: str) -> Path:
    from lionagi._paths import checked_lionagi_home

    home = checked_lionagi_home(f"the {provider} {kind} probe records")
    return home / f"{provider}-{kind}-probes"


def _prepare_record(
    binary: str,
    read_version: Callable[[str], str | None],
    read_digest: Callable[[str], str | None],
    record_path: Callable[[str, str, str], Path],
    record_format: int,
) -> tuple[Path, dict[str, Any]]:
    resolved = os.path.realpath(binary)
    version = read_version(binary)
    if version is None:
        raise RuntimeError(f"the version of {binary!r} cannot be read")
    sha256 = read_digest(resolved)
    if sha256 is None:
        raise RuntimeError(f"the bytes of {binary!r} cannot be read")
    path = record_path(resolved, version, sha256)
    path.parent.mkdir(parents=True, exist_ok=True)
    return path, {"format": record_format, "binary": resolved, "version": version, "sha256": sha256}


def _replace_record(path: Path, record: dict[str, Any]) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)
