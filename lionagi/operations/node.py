import asyncio
import logging
from typing import Any, ClassVar, Literal
from uuid import UUID

from pydantic import BaseModel, Field, PrivateAttr, field_serializer

from lionagi import ln
from lionagi._errors import ExecutionError, OperationError
from lionagi.protocols.generic.element import ID
from lionagi.protocols.generic.event import EventStatus, Execution
from lionagi.protocols.graph.graph import Node

BranchOperations = Literal[
    "chat",
    "operate",
    "communicate",
    "parse",
    "ReAct",
    "interpret",
    "act",
    "ReActStream",
    "run",
    "chat_and_record",
]

logger = logging.getLogger("operation")


class Operation(Node):
    """One operation of a Branch as a node of a flow graph, with the state of its execution: status,
    duration, response and error. Set ``_branch`` before calling ``invoke()``."""

    operation: BranchOperations | str
    parameters: dict[str, Any] | BaseModel = Field(
        default_factory=dict,
        description="Parameters for the operation",
        exclude=True,
    )
    execution: Execution = Field(default_factory=Execution)
    _branch: Any = PrivateAttr(default=None)
    # made when it is first asked for, and set once the operation has ended
    _completion_event: asyncio.Event | None = PrivateAttr(default=None)

    _TERMINAL_STATUSES: ClassVar[frozenset[EventStatus]] = frozenset(
        {
            EventStatus.COMPLETED,
            EventStatus.FAILED,
            EventStatus.CANCELLED,
            EventStatus.ABORTED,
            EventStatus.SKIPPED,
        }
    )

    @property
    def completion_event(self) -> asyncio.Event:
        if self._completion_event is None:
            self._completion_event = asyncio.Event()
            if self.execution.status in self._TERMINAL_STATUSES:
                self._completion_event.set()
        return self._completion_event

    @field_serializer("execution")
    def _serialize_execution(self, val: Execution) -> dict:
        return val.to_dict()

    @property
    def status(self) -> EventStatus:
        return self.execution.status

    @status.setter
    def status(self, val: EventStatus | str) -> None:
        if isinstance(val, str):
            if val not in EventStatus.allowed():
                raise ValueError(f"Invalid status: {val}")
            val = EventStatus(val)
        if isinstance(val, EventStatus):
            self.execution.status = val
            if val in self._TERMINAL_STATUSES and self._completion_event is not None:
                self._completion_event.set()
        else:
            raise ValueError(f"Invalid status type: {type(val)}. Expected EventStatus or str.")

    @property
    def branch_id(self) -> UUID | None:
        if a := self.metadata.get("branch_id"):
            return ID.get_id(a)

    @branch_id.setter
    def branch_id(self, value: str | UUID | None):
        if value is None:
            self.metadata.pop("branch_id", None)
        else:
            self.metadata["branch_id"] = str(value)

    @property
    def graph_id(self) -> str | None:
        if a := self.metadata.get("graph_id"):
            return ID.get_id(a)

    @graph_id.setter
    def graph_id(self, value: str | UUID | None):
        if value is None:
            self.metadata.pop("graph_id", None)
        else:
            self.metadata["graph_id"] = str(value)

    @property
    def request(self) -> dict:
        params = self.parameters
        if hasattr(params, "model_dump"):
            params = params.model_dump()
        elif hasattr(params, "dict"):
            params = params.dict()

        return params if isinstance(params, dict) else {}

    @property
    def response(self):
        return self.execution.response if self.execution else None

    async def invoke(self) -> None:
        """Runs the operation once, from PENDING. An exception is its error, with the status FAILED; a
        cancellation is its error too, with the status CANCELLED, and is raised."""
        if self.execution.status != EventStatus.PENDING:
            return

        self.execution.status = EventStatus.PROCESSING
        start = ln.now_utc().timestamp()

        try:
            result = await self._invoke()
            self.execution.response = result
            self.status = EventStatus.COMPLETED
        except Exception as e:
            self.status = EventStatus.FAILED
            self.execution.add_error(e)
        except BaseException as e:
            self.execution.add_error(e)
            self.status = EventStatus.CANCELLED
            raise
        finally:
            self.execution.duration = ln.now_utc().timestamp() - start

    @classmethod
    def from_dict(cls, data: dict) -> "Operation":
        raise NotImplementedError("Cannot recreate an operation once it's done.")

    async def _invoke(self):
        """Execute the operation on the pre-set branch; called by invoke()."""
        branch = self._branch
        if branch is None:
            raise ExecutionError(
                "Operation._branch must be set before invoke(). "
                "Use operation._branch = branch before calling invoke()."
            )

        meth = branch.get_operation(self.operation)
        if meth is None:
            raise OperationError(f"Unsupported operation type: {self.operation}")

        self.branch_id = branch.id

        request = self.request
        if self.operation == "ReActStream":
            res = []
            async for i in meth(**request):
                res.append(i)
            return res
        return await meth(**request)


def create_operation(
    operation: BranchOperations | str,
    parameters: dict[str, Any] | BaseModel = None,
    **kwargs,
):
    """Create an Operation node."""
    return Operation(operation=operation, parameters=parameters, **kwargs)
