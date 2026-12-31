# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""What an operation of a flow returns to add work to it or to escalate."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

__all__ = (
    "EscalationRequest",
    "SpawnRequest",
)


_SpawnOperation = Literal["operate", "chat", "communicate", "ReAct"]


class _EmissionModel(BaseModel):
    """Private base for all emission contracts; extra='forbid'."""

    model_config = ConfigDict(extra="forbid")


class EscalationRequest(_EmissionModel):
    """Hand off to a human or higher authority, or ask for help while continuing."""

    reason: str = Field(
        description="Why escalation is needed — the blocker, uncertainty, or decision beyond your authority."
    )
    context: dict = Field(
        default_factory=dict,
        description="Structured context the recipient needs to decide (relevant state, options).",
    )
    urgency: Literal["fyi", "blocked"] = Field(
        default="blocked",
        description=(
            "'fyi': soft — you are continuing, this is informational (a help signal). "
            "'blocked': hard — you cannot proceed until this is resolved (the default)."
        ),
    )
    from_role: str | None = Field(default=None, description="The role raising the escalation.")


class SpawnRequest(_EmissionModel):
    """Request to add a new operation to the running workflow."""

    instruction: str = Field(
        description="The new unit of work, stated as a concrete, self-contained objective."
    )
    assignee: str | None = Field(
        default=None,
        description="Role to execute it (researcher, implementer, critic, ...). "
        "Omit to reuse the emitter's own role/branch.",
    )
    operation: _SpawnOperation = Field(
        default="operate",
        description="lionagi operation to run: operate | chat | communicate | ReAct. Default operate.",
    )
    independent: bool = Field(
        default=False,
        description="If true the new op starts immediately with no dependency on you. "
        "If false (default) it runs after you and inherits your output as context.",
    )
    reason: str | None = Field(
        default=None,
        description="Why this work is needed now and why it fell outside the original plan.",
    )
