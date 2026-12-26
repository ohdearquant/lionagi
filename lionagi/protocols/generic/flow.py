# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import threading
from typing import Any, Generic, TypeVar
from uuid import UUID

from pydantic import Field, PrivateAttr, model_validator
from typing_extensions import Self  # noqa: UP035

from lionagi._errors import ItemExistsError, ItemNotFoundError
from lionagi.ln._utils import quick_factory

from .element import ID, Element
from .pile import Pile
from .progression import Progression

__all__ = ("Flow",)

E = TypeVar("E", bound=Element)
P = TypeVar("P", bound=Progression)


class Flow(Element, Generic[E, P]):
    """Workflow state: item Pile + named Progressions with referential integrity and RLock."""

    name: str | None = Field(
        default=None,
        description="Optional name for this flow.",
    )
    items: Pile[E] = Field(
        default_factory=Pile,
        description="Items that progressions reference.",
    )
    progressions: Pile[P] = Field(
        default_factory=Pile,
        description="Workflow stages as named progressions.",
    )
    _progression_names: dict[str, UUID] = PrivateAttr(default={})
    _lock: threading.RLock = PrivateAttr(default_factory=quick_factory(threading.RLock))

    @staticmethod
    def _check_progression_items(prog: Progression, item_ids: set[UUID]) -> None:
        missing = set(prog) - item_ids
        if missing:
            raise ItemNotFoundError(
                f"Progression '{prog.name}' references missing items: {missing}"
            )

    @model_validator(mode="after")
    def _validate_referential_integrity(self) -> Self:
        """Validate all progression UUIDs exist in items pile."""
        item_ids = set(self.items.keys())
        for prog in self.progressions:
            self._check_progression_items(prog, item_ids)
        return self

    @staticmethod
    def _index_progression_names(progressions: Any) -> dict[str, UUID]:
        """Map each named progression to its id, rejecting duplicate names.

        add_progression enforces name uniqueness; construction and
        deserialization must enforce the same invariant, otherwise a
        later-listed progression silently shadows an earlier one in the name
        index and the earlier one becomes unreachable by name.
        """
        names: dict[str, UUID] = {}
        for progression in progressions:
            if progression.name:
                if progression.name in names:
                    raise ItemExistsError(
                        f"Progression with name '{progression.name}' already exists."
                    )
                names[progression.name] = progression.id
        return names

    def model_post_init(self, __context: Any) -> None:
        """Rebuild _progression_names index from progressions."""
        super().model_post_init(__context)
        self._progression_names = self._index_progression_names(self.progressions)

    # ==================== Serialization ====================

    def to_dict(self, mode="python", **kw):
        """Serialize with nested Pile.to_dict() to preserve lion_class for polymorphic round-trips."""
        if mode == "python":
            dict_ = self._to_dict(**kw)
            dict_["items"] = self.items.to_dict()
            dict_["progressions"] = self.progressions.to_dict()
            return dict_
        return super().to_dict(mode=mode, **kw)

    @classmethod
    def _coerce_pile(cls, value: Any) -> Pile:
        """Coerce dict, list, or Pile to a Pile instance."""
        if isinstance(value, Pile):
            return value
        if isinstance(value, dict):
            return Pile.from_dict(value)
        if isinstance(value, list):
            return Pile(collections=value)
        return value

    @classmethod
    def from_dict(cls, data: dict) -> Flow:
        """Rebuild nested Piles and canonicalize UUID, string, or Observable IDs.

        Objects exposing ``id`` resolve through it; stringification alone is not
        an ID. Piles need explicit reconstruction for polymorphic round trips.
        """
        data = data.copy()
        # Copy the nested metadata dict: data.copy() is shallow, so popping
        # lion_class off the original would mutate the caller's snapshot.
        metadata = dict(data.pop("metadata", None) or {})
        metadata.pop("lion_class", None)

        # Coerce scalar fields that model_construct won't validate
        if "id" in data and not isinstance(data["id"], UUID):
            data["id"] = ID.get_id(data["id"])

        items = cls._coerce_pile(data.pop("items", None)) or Pile()
        progressions = cls._coerce_pile(data.pop("progressions", None)) or Pile()

        item_ids = set(items.keys())
        for prog in progressions:
            cls._check_progression_items(prog, item_ids)

        flow = cls.model_construct(
            items=items,
            progressions=progressions,
            metadata=metadata,
            **data,
        )
        # Rebuild private attrs that model_construct skips
        flow._lock = threading.RLock()
        flow._progression_names = cls._index_progression_names(flow.progressions)
        return flow

    # ==================== Progression Management ====================

    def add_progression(self, progression: P) -> None:
        """Add progression; raises ItemExistsError on duplicate name, ItemNotFoundError on missing items."""
        with self._lock:
            if progression.name and progression.name in self._progression_names:
                raise ItemExistsError(f"Progression with name '{progression.name}' already exists.")

            item_ids = set(self.items.keys())
            missing = set(progression) - item_ids
            if missing:
                raise ItemNotFoundError(f"Progression references missing items: {missing}")

            self.progressions.include(progression)
            if progression.name:
                self._progression_names[progression.name] = progression.id

    def _purge_name_index(self, uid: UUID) -> None:
        """Drop every name-index entry pointing at `uid`, however it got there."""
        stale = [name for name, pid in self._progression_names.items() if pid == uid]
        for name in stale:
            del self._progression_names[name]

    def remove_progression(self, key: UUID | str | P) -> None:
        """Remove progression by UUID, name, or instance; raises ItemNotFoundError if absent."""
        with self._lock:
            if isinstance(key, str):
                prog = self.get_progression(key)
                self._purge_name_index(prog.id)
                self.progressions.pop(prog.id)
                return

            uid = ID.get_id(key)
            self.progressions[uid]
            self._purge_name_index(uid)
            self.progressions.pop(uid)

    def get_progression(self, key: UUID | str | P) -> P:
        """Return progression by UUID, name, or instance; raises ItemNotFoundError if absent."""
        with self._lock:
            if isinstance(key, str):
                uid = self._progression_names.get(key)
                if uid is not None:
                    prog = self.progressions.get(uid, None)
                    # A progression's `name` can be mutated directly (Progression
                    # has no back-reference to this Flow), so a stored index
                    # entry can point at a progression removed or renamed away
                    # from `key`. Treat that as stale rather than trusting it.
                    if prog is not None and prog.name == key:
                        return prog
                    del self._progression_names[key]

                # Live scan repairs the index for a progression whose current
                # name matches `key` but was never (or no longer) indexed.
                for prog in self.progressions:
                    if prog.name == key:
                        self._progression_names[key] = prog.id
                        return prog

                try:
                    uid = ID.get_id(key)
                    return self.progressions[uid]
                except Exception as exc:
                    raise ItemNotFoundError(f"Progression '{key}' not found in flow") from exc

            uid = key.id if isinstance(key, Progression) else key
            return self.progressions[uid]

    # ==================== Item Management ====================

    def add_item(
        self,
        item: E,
        progressions: list[UUID | str | P] | UUID | str | P | None = None,
    ) -> None:
        """Add item to the pile and optionally append it to named progressions."""
        with self._lock:
            resolved: list[P] = []
            if progressions is not None:
                if isinstance(progressions, str | UUID | Progression):
                    progs_list = [progressions]
                else:
                    progs_list = list(progressions)

                # Resolve every reference through the owned progression pile,
                # including bare Progression instances: appending to an unowned
                # progression would mutate an ordering the flow does not track.
                for p in progs_list:
                    resolved.append(self.get_progression(p))

            self.items.include(item)

            for prog in resolved:
                prog.append(item)

    def remove_item(self, item_id: UUID | str | Element) -> None:
        """Remove item from the pile and all progressions; raises ItemNotFoundError if absent."""
        with self._lock:
            uid = ID.get_id(item_id)

            for progression in self.progressions:
                if uid in progression:
                    progression.exclude(uid)

            self.items.pop(uid)

    def clear(self) -> None:
        """Clear all items and progressions."""
        with self._lock:
            self.items.clear()
            self.progressions.clear()
            self._progression_names.clear()

    def __repr__(self) -> str:
        name_str = f", name='{self.name}'" if self.name else ""
        return f"Flow(items={len(self.items)}, progressions={len(self.progressions)}{name_str})"

    def __len__(self) -> int:
        return len(self.items)
