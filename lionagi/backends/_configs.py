"""The constants of each provider, read from `configs/<provider>.toml` beside this module: where it is asked, the
variable its key is in, its models and the input they take, its prices, and the words its answers use.

A server that speaks the OpenAI chat protocol needs no more than its file to be in the catalog."""

from __future__ import annotations

import tomllib
from functools import cache
from pathlib import Path
from typing import Any

_FILES = Path(__file__).with_name("configs")


def names() -> list[str]:
    """Every provider that has a file, in the order of their names."""
    return sorted(path.stem for path in _FILES.glob("*.toml"))


@cache
def of(provider: str) -> dict[str, Any]:
    """What the file of `provider` says. It is read once, and no caller changes it."""
    return tomllib.loads((_FILES / f"{provider}.toml").read_text(encoding="utf-8"))
