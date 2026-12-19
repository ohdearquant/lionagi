# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Scratch directories and command options shared by the provider probes."""

import argparse
import os
import shutil
import tempfile
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, TypeVar

_Result = TypeVar("_Result")


def _scratch_path(scratch: Path | str | None, name: str, directory: str) -> Path:
    from lionagi import _paths

    chosen = (
        scratch
        if scratch is not None
        else _paths.checked_lionagi_home(f"the {name} probe scratch directory")
        / "state"
        / directory
    )
    return Path(os.path.realpath(os.path.expanduser(chosen)))


def _make_parent(scratch: Path | str | None, name: str, directory: str) -> Path:
    parent = _scratch_path(scratch, name, directory)
    parent.mkdir(parents=True, exist_ok=True)
    return parent


def _in_root(parent: Path, run: Callable[[Path], _Result]) -> _Result:
    root = Path(os.path.realpath(tempfile.mkdtemp(prefix="p-", dir=parent)))
    try:
        return run(root)
    finally:
        shutil.rmtree(root, ignore_errors=True)


def _root_spellings(named: Sequence[str]) -> list[Path]:
    roots: list[Path] = []
    for name in named:
        for spelling in (os.path.abspath(name), os.path.realpath(name)):
            if Path(spelling) not in roots:
                roots.append(Path(spelling))
    return roots


def _union(run: Mapping[str, Any]) -> list[str]:
    return sorted({name for names in run["offered"] for name in names})


def _basic_args(
    argv: Sequence[str] | None, module: str, command: str, scratch_help: str
) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog=f"python -m lionhub.providers.{module}")
    parser.add_argument("--binary", help=f"{command} binary to probe (default: {command} on PATH)")
    parser.add_argument("--scratch", help=scratch_help)
    return parser.parse_args(argv)
