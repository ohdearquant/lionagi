"""An operation of a flow: what is called, what it waits for, what became of it (ADR-0164 D2), and what it returns
to add work to the flow or to escalate."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any, Literal, NoReturn
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, field_serializer

from lionagi.conversation.element import Element, EventStatus, Execution

__all__ = ("BranchOperations", "EscalationRequest", "FlowEvent", "Operation", "SpawnRequest")

BranchOperations = Literal[
    "chat",
    "operate",
    "communicate",
    "parse",
    "ReAct",
    "act",
    "ReActStream",
    "run",
    "chat_and_record",
]


@dataclass(slots=True)
class FlowEvent:
    """One operation of a flow, once it is over, as `Session.flow_stream` tells of it."""

    operation_id: str
    name: str
    status: str  # "completed" | "failed" | "skipped" | "cancelled"
    result: Any
    spawned: bool = False  # whether the flow added it

    @property
    def ok(self) -> bool:
        return self.status == "completed"


class Operation(Element):
    """One operation of a flow. `depends_on` are the ids of those it waits for. `when` is asked once they are
    over, with the results of those that succeeded, by id, and the context the flow shares: when it says no,
    the operation is skipped.

    It is run once, whichever flow it is given to, and is in one flow at a time.
    """

    model_config = ConfigDict(validate_assignment=True)

    operation: BranchOperations | str = Field(
        description="The name of a method of the Branch, or of a function registered with the Session"
    )
    parameters: dict[str, Any] | BaseModel = Field(
        default_factory=dict, exclude=True, description="The arguments, by name"
    )
    name: str | None = Field(
        None, description="What it is called in events and in the flow's record"
    )
    depends_on: tuple[UUID, ...] = ()
    when: Callable[[Mapping[UUID, Any], Mapping[str, Any]], bool | Awaitable[bool]] | None = Field(
        None, exclude=True
    )
    branch_id: UUID | None = Field(
        None, description="The Branch to run on, and then the one it ran on"
    )
    inherit_context: bool = Field(
        False, description="Begin with the conversation of the first it depends on"
    )
    is_gate: bool = Field(
        False, description="Close the way to what depends on it when it refuses or fails"
    )
    execution: Execution = Field(default_factory=Execution)
    retry: Operation | None = Field(
        None, exclude=True, description="The try that followed this one, when it asked for another"
    )

    _flow: Any = PrivateAttr(default=None)  # the flow that has it now

    @field_serializer("execution")
    def _serialize_execution(self, val: Execution) -> dict[str, Any]:
        return val.to_dict()

    @property
    def status(self) -> EventStatus:
        return self.execution.status

    @status.setter
    def status(self, val: EventStatus | str) -> None:
        self.execution.status = EventStatus(val)

    @property
    def response(self) -> Any:
        """What it returned. Of one that a gate or a failure skipped it says why."""
        return self.execution.response

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> NoReturn:
        raise NotImplementedError("Cannot recreate an operation once it's done.")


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
