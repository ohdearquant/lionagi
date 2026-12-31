# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""The operations of a flow, added one after the other (ADR-0164 D1, D2)."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable, Mapping
from typing import TYPE_CHECKING, Any
from uuid import UUID

from lionagi._errors import OperationError
from lionagi.protocols.generic.element import ID

from .node import Operation

if TYPE_CHECKING:
    from lionagi.conversation import Branch

__all__ = ("Builder",)


class Builder:
    """Makes the operations of a flow. More may be added once a flow of them is over: the next one runs those."""

    def __init__(self, name: str = "flow") -> None:
        self.name = name
        self.last_operation_id: UUID | None = None
        self._operations: list[Operation] = []
        self._ids: set[UUID] = set()

    def add_operation(
        self,
        operation: str,
        node_id: str | None = None,
        depends_on: Iterable[UUID | str] | None = None,
        inherit_context: bool = False,
        is_gate: bool = False,
        branch: Branch | ID.Ref | None = None,
        when: Callable[[Mapping[UUID, Any], Mapping[str, Any]], bool | Awaitable[bool]]
        | None = None,
        **parameters: Any,
    ) -> UUID:
        """Adds an operation and gives its id. `parameters` are the arguments it is called with, and `node_id` is
        its name.

        `depends_on` are the ids of the operations it waits for. Left out, it waits for the one added before it,
        so a chain needs no ids. `[]` is none, which lets several start together. An id this builder does not
        know is an `OperationError`, and nothing is added.

        With `inherit_context` it begins with the conversation of the first of those. `when` is asked once they
        are over, with the results of those that succeeded, by id, and the context the flow shares: when it says
        no, the operation is skipped. An operation with `is_gate` closes the way to everything after it when its
        result holds `"gate_verdict": "reject"`, or when it fails.
        """
        if isinstance(depends_on, str) or ID.is_id(depends_on):
            raise OperationError(
                f"depends_on takes a list of ids, not one id: write [{str(depends_on)!r}]"
            )
        if depends_on is None:
            waits_for = [] if self.last_operation_id is None else [self.last_operation_id]
        else:  # an id may be given as text
            waits_for = [ID.get_id(dep) if ID.is_id(dep) else dep for dep in depends_on]
            if unknown := [str(dep) for dep in waits_for if dep not in self._ids]:
                raise OperationError(
                    f"depends_on names no operation of this builder: {', '.join(unknown)}. "
                    "Give a list of the ids its methods returned"
                )
        added = Operation(
            operation=operation,
            parameters=parameters,
            name=node_id or None,
            depends_on=tuple(dict.fromkeys(waits_for)),
            when=when,
            branch_id=ID.get_id(branch) if branch else None,
            inherit_context=inherit_context and bool(waits_for),
            is_gate=is_gate,
        )
        self._operations.append(added)
        self._ids.add(added.id)
        self.last_operation_id = added.id
        return added.id

    def get_graph(self) -> list[Operation]:
        """The operations in the order they were added, for `Session.flow`. It is the builder's own list: what is
        added later is in it."""
        return self._operations
