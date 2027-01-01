# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

from typing import Protocol, runtime_checkable

__all__ = ("Observable",)


@runtime_checkable
class Observable(Protocol):
    """A thing with durable identity, held by its id in a Session or a store.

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
