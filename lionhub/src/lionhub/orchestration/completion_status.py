# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""A run's own report of whether its task is finished (ADR-0064).

A profile that sets ``completion_status: true`` asks the model, in its system prompt, to end
its final message with the line ``Completion: done`` or ``Completion: incomplete``. When a
`li agent` run of that profile ends normally and the last line of its final message reads
``Completion: incomplete``, the run ends ``failed`` with the reason
``run.failed.ended_incomplete`` and the command exits 1. A final message without that line
ends as before, and a profile that does not set the key is neither asked nor checked.
"""

from __future__ import annotations

import re

__all__ = (
    "COMPLETION_STATUS_INSTRUCTION",
    "DONE",
    "INCOMPLETE",
    "RunEndedIncompleteError",
    "read_completion_status",
    "with_completion_status_instruction",
)

#: The task is finished.
DONE = "done"
#: Work remains.
INCOMPLETE = "incomplete"

#: Added to the system prompt of a run whose profile sets ``completion_status``.
COMPLETION_STATUS_INSTRUCTION = (
    "When you stop, end your final message with a line of its own that says whether the "
    "task is finished: `Completion: done` when it is, or `Completion: incomplete` when work "
    "remains, for example because a step was refused or failed."
)


def with_completion_status_instruction(system_prompt: str) -> str:
    """*system_prompt* with :data:`COMPLETION_STATUS_INSTRUCTION` after it."""
    head = system_prompt.rstrip()
    return f"{head}\n\n{COMPLETION_STATUS_INSTRUCTION}" if head else COMPLETION_STATUS_INSTRUCTION


_STATUS_LINE = re.compile(r"completion\s*:\s*(done|incomplete)\.?", re.IGNORECASE)
# Emphasis or code marks a model may put around the line.
_WRAPPING = "*_` \t"


def read_completion_status(text: str | None) -> str | None:
    """DONE or INCOMPLETE as the last non-empty line of *text* reports it, else None.

    Only the last line counts, so a message that quotes the line and then goes on reports
    nothing. The line may sit inside emphasis or code marks and end with a full stop.
    """
    if not text:
        return None
    last = next((line for line in reversed(text.splitlines()) if line.strip()), None)
    if last is None:
        return None
    match = _STATUS_LINE.fullmatch(last.strip(_WRAPPING))
    return match.group(1).lower() if match else None


class RunEndedIncompleteError(Exception):
    """The end of a run whose final message reported its task incomplete.

    Never raised. A run hands it to its teardown as the run's terminal exception, so every
    place that resolves the run's reason from its status and exception names
    ``run.failed.ended_incomplete`` rather than ``run.failed.exception``.
    """

    def __init__(self) -> None:
        super().__init__(
            "The run's final message reported its task unfinished (Completion: incomplete)."
        )
