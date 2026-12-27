# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from dataclasses import dataclass

from lionagi.ln.types import Enum

__all__ = ("LoopDirective", "LoopControl", "LoopBreak")


class LoopDirective(Enum):
    CONTINUE = "continue"
    CANCEL = "cancel"
    BREAK = "break"


@dataclass(frozen=True, slots=True)
class LoopControl:
    directive: LoopDirective
    reason: str | None = None


class LoopBreak(Exception):  # noqa: N818
    """Raised out of `Branch.run` when a program told it to stop with `LoopDirective.BREAK`."""

    def __init__(self, reason: str | None = None) -> None:
        super().__init__(reason or "the run was told to stop")
        self.reason = reason
