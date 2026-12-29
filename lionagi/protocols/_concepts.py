# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

from abc import ABC, abstractmethod
from typing import Generic, Protocol, TypeVar, runtime_checkable

E = TypeVar("E")


__all__ = (
    "Observer",
    "Manager",
    "Relational",
    "Sendable",
    "Observable",
    "Condition",
    "Collective",
    "Ordering",
)


class Observer(ABC):  # noqa: B024
    """Base for all observers."""

    pass


class Manager(Observer):
    """Base for all managers."""

    pass


class Relational(ABC):  # noqa: B024
    """Base for graph-connectable objects."""

    pass


class Sendable(ABC):  # noqa: B024
    """Sendable entities must define 'sender' and 'recipient'."""

    pass


@runtime_checkable
class Observable(Protocol):
    """A thing with durable identity, held by its id in a graph, a Session or a store.

    Admission is structural, not nominal: any object exposing ``id`` satisfies
    ``isinstance(obj, Observable)``, whether or not it inherits this class.
    This is intentional (see CLAUDE.md, "Key Design Patterns") and guarded by
    ``tests/protocols/test_observable_protocol.py`` -- do not narrow it to
    inheritance-only admission.
    """

    @property
    def id(self) -> object:
        """Unique, durable identifier."""
        ...


class Condition(ABC):
    """Base for conditions."""

    @abstractmethod
    async def apply(self, *args, **kwargs) -> bool:
        pass


class Collective(ABC, Generic[E]):
    """Base for collections of elements."""

    @abstractmethod
    def include(self, item, /):
        pass

    @abstractmethod
    def exclude(self, item, /):
        pass


class Ordering(ABC, Generic[E]):
    """Base for element orderings."""

    @abstractmethod
    def include(self, item, /):
        pass

    @abstractmethod
    def exclude(self, item, /):
        pass
