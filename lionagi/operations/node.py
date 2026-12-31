"""An operation of a flow: what is called, what it waits for, and what became of it (ADR-0164 D2)."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any, Literal, NoReturn
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, field_serializer

from lionagi.protocols.generic.element import Element
from lionagi.protocols.generic.event import EventStatus, Execution

__all__ = ("BranchOperations", "FlowEvent", "Operation")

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
