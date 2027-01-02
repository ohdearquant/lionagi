"""An answer given as it is written (lionagi ADR-0159 D12)."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass

from .record import whole_text

__all__ = ("AnswerPart", "Parts")


@dataclass(frozen=True, slots=True)
class AnswerPart:
    """A piece of an answer that is still being written, and the attempt at the answer it is of, counted from
    1. An attempt that fails is begun again, and what came under its number is then to be thrown away. The first
    part of the next one has no text when there is none to give yet."""

    text: str
    attempt: int = 1


class Parts:
    """Gives the pieces of one answer on as they come, up to where `begins` first matches: from there the text
    may be something else than what the reader is to be given, so it is held. `end` takes the whole answer as
    the reader will have it and gives what of it was not given yet."""

    def __init__(self, give: Callable[[AnswerPart], None], begins: re.Pattern[str]) -> None:
        self._give, self._begins = give, begins
        self._attempt = 1
        self._given: list[str] = []  # of this attempt
        self._held = ""
        self._stale = False  # the reader has text of an attempt that failed, and was not told so

    def add(self, part: AnswerPart) -> None:
        if part.attempt != self._attempt:
            self._stale = self._stale or bool(self._given)
            self._attempt, self._given, self._held = part.attempt, [], ""
        # the last character given tells whether what is held begins a word
        before = self._given[-1][-1] if self._given else ""
        text = before + self._held + part.text
        found = self._begins.search(text, len(before))
        end = len(text) if found is None else found.start()
        if len(before) < end == len(text) and "\ud800" <= text[-1] <= "\udbff":
            end -= 1  # half a character, whose other half the next piece may begin with
        self._held = text[end:]
        self._hand(text[len(before) : end])

    def end(self, text: str) -> None:
        """Gives the rest of `text`. White space at the ends may differ from that of the pieces."""
        text, given = whole_text(text), "".join(self._given).lstrip()
        whole = text.lstrip() if self._given else text
        self._hand(whole[len(given) :] if whole.startswith(given) else "")

    def _hand(self, text: str) -> None:
        text = whole_text(text)
        if text or self._stale:
            self._stale = False
            self._give(AnswerPart(text, self._attempt))
        if text:
            self._given.append(text)
