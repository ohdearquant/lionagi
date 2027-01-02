# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Texts that a model is shown right before the instruction, and that no message of the Branch keeps (ADR-0008)."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Protocol, runtime_checkable

from lionagi.ln._tokens import count_tokens

if TYPE_CHECKING:
    from lionagi.conversation import Branch
    from lionagi.protocols.messages.instruction import Instruction

__all__ = (
    "ContextProvider",
    "ProviderReport",
    "ContextProviderRegistry",
)

logger = logging.getLogger(__name__)


@runtime_checkable
class ContextProvider(Protocol):
    """Anything that has a text for a model before it is asked, or None."""

    async def provide(self, branch: Branch, instruction: Instruction) -> str | None: ...


@dataclass(frozen=True)
class ProviderReport:
    """What the providers gave for one run. `fired` has the name and the tokens of each text in `blocks`,
    `skipped` the names of those whose text was over a limit, and `failed` of those that raised or gave no text."""

    blocks: list[str] = field(default_factory=list)
    fired: list[dict] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class _Entry:
    provider: ContextProvider
    priority: int
    max_tokens: int | None
    name: str


class ContextProviderRegistry:
    """The context providers of a Branch, in the order their texts are shown."""

    def __init__(self, budget: int | None = None):
        self.budget = budget
        self._entries: list[_Entry] = []

    @property
    def budget(self) -> int | None:
        """The most tokens that the texts may have together. None is no limit."""
        return self._budget

    @budget.setter
    def budget(self, tokens: int | None) -> None:
        self._budget = _limit("budget", tokens)

    def register(
        self,
        provider: ContextProvider,
        *,
        priority: int = 0,
        max_tokens: int | None = None,
        name: str | None = None,
    ) -> None:
        """Has *provider* asked whenever a model is about to be. The model reads *name* beside the text.

        A text over *max_tokens* is left out. When all are over the `budget`, a higher *priority* is taken first."""
        name = name or getattr(provider, "name", None) or type(provider).__name__
        self._entries.append(_Entry(provider, priority, _limit("max_tokens", max_tokens), name))

    def copy(self) -> ContextProviderRegistry:
        """The same providers and limits, in a registry that changes by itself."""
        copy = ContextProviderRegistry(self._budget)
        copy._entries = self._entries.copy()
        return copy

    def __bool__(self) -> bool:
        return bool(self._entries)

    @property
    def names(self) -> list[str]:
        return [entry.name for entry in self._entries]

    def __len__(self) -> int:
        return len(self._entries)

    async def gather(self, branch: Branch, instruction: Instruction) -> ProviderReport:
        """Asks all providers at the same time. One that fails is logged, and the others count."""
        report = ProviderReport()
        entries = tuple(self._entries)
        answers = await asyncio.gather(
            *(_asked(entry.provider, branch, instruction) for entry in entries),
            return_exceptions=True,  # also of one that was cancelled by itself
        )
        given: list[tuple[int, _Entry, str, int]] = []
        for at, (entry, answer) in enumerate(zip(entries, answers, strict=True)):
            if isinstance(answer, BaseException):
                logger.warning("context provider %r raised; skipping", entry.name, exc_info=answer)
                report.failed.append(entry.name)
            elif answer is not None:
                text, tokens = answer
                if entry.max_tokens is not None and tokens > entry.max_tokens:
                    report.skipped.append(entry.name)
                else:
                    given.append((at, entry, text, tokens))

        kept, left = given, self._budget
        if left is not None:
            kept = []
            for one in sorted(given, key=lambda one: one[1].priority, reverse=True):
                _, entry, _, tokens = one
                if tokens > left:
                    report.skipped.append(entry.name)
                else:
                    left -= tokens
                    kept.append(one)
            kept.sort(key=lambda one: one[0])
        for _, entry, text, tokens in kept:
            report.blocks.append(text)
            report.fired.append({"provider_name": entry.name, "tokens": tokens})
        return report


def _limit(name: str, tokens: int | None) -> int | None:
    if tokens is not None and tokens < 1:
        raise ValueError(f"{name} is at least one token, or None for no limit, and not {tokens}")
    return tokens


async def _asked(
    provider: ContextProvider, branch: Branch, instruction: Instruction
) -> tuple[str, int] | None:
    text = await provider.provide(branch, instruction)
    if text is not None and not isinstance(text, str):
        raise TypeError("context provider output must be a string or None")
    return (text, count_tokens(text)) if text and text.strip() else None
