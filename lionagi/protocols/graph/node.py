# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import warnings
from typing import Any, ClassVar

from pydantic import BaseModel, field_serializer, field_validator

from lionagi._class_registry import LION_CLASS_REGISTRY
from lionagi._deprecation import REMOVAL_RELEASE
from lionagi._moved import HUB_STAYS
from lionagi.adapters._base import Adaptable, AdapterNotFoundError, AsyncAdaptable
from lionagi.ln import json_loads, now_utc
from lionagi.ln.types import DataClass

from .._concepts import Relational
from ..generic.element import Element

_ADAPTER_REGISTERED = False
_POSTGRES_ADAPTER_KEY = "lionagi_async_pg"


class Node(Element, Relational, AsyncAdaptable, Adaptable):
    """Graph node with content, optional embedding, and lifecycle methods driven by node_config."""

    node_config: ClassVar[Any] = None

    content: Any = None
    embedding: list[float] | None = None

    @classmethod
    def __pydantic_init_subclass__(cls, **kwargs: Any) -> None:
        """Register subclass in the global class registry."""
        super().__pydantic_init_subclass__(**kwargs)
        LION_CLASS_REGISTRY[cls.class_name(full=True)] = cls

    @field_validator("embedding", mode="before")
    def _parse_embedding(cls, value: list[float] | str | None) -> list[float] | None:
        if value is None:
            return None
        if isinstance(value, str):
            try:
                loaded = json_loads(value)
                if not isinstance(loaded, list):
                    raise ValueError
                return [float(x) for x in loaded]
            except Exception as e:
                raise ValueError("Invalid embedding string.") from e
        if isinstance(value, list):
            try:
                return [float(x) for x in value]
            except Exception as e:
                raise ValueError("Invalid embedding list.") from e
        raise ValueError("Invalid embedding type; must be list or JSON-encoded string.")

    async def adapt_to_async(self, obj_key: str, many=False, **kwargs: Any) -> Any:
        # Only register postgres adapter if this specific operation needs it
        if obj_key == _POSTGRES_ADAPTER_KEY:
            _ensure_postgres_adapter(type(self))

        kwargs["adapt_meth"] = "to_dict"
        kwargs["adapt_kw"] = {"mode": "db"}
        return await super().adapt_to_async(obj_key=obj_key, many=many, **kwargs)

    @classmethod
    async def adapt_from_async(
        cls,
        obj: Any,
        obj_key: str,
        many=False,
        **kwargs: Any,
    ) -> Node:
        # Only register postgres adapter if this specific operation needs it
        if obj_key == _POSTGRES_ADAPTER_KEY:
            _ensure_postgres_adapter(cls)

        kwargs["adapt_meth"] = "from_dict"
        return await super().adapt_from_async(obj, obj_key=obj_key, many=many, **kwargs)

    def adapt_to(self, obj_key: str, many=False, **kwargs: Any) -> Any:
        """Serialize this Node via a registered adapter."""
        kwargs["adapt_meth"] = "to_dict"
        kwargs["adapt_kw"] = {"mode": "db"}
        return super().adapt_to(obj_key=obj_key, many=many, **kwargs)

    @classmethod
    def adapt_from(
        cls,
        obj: Any,
        obj_key: str,
        many=False,
        **kwargs: Any,
    ) -> Node:
        """Construct a Node from an external format via a registered adapter."""
        kwargs["adapt_meth"] = "from_dict"
        return super().adapt_from(obj, obj_key=obj_key, many=many, **kwargs)

    @field_serializer("content")
    def _serialize_content(self, value: Any) -> Any:
        if isinstance(value, Element):
            return value.to_dict()
        if isinstance(value, BaseModel):
            return value.model_dump()
        if isinstance(value, DataClass):
            return value.to_dict(exclude=value._config.serialize_exclude or None)
        return value

    @field_validator("content", mode="before")
    def _validate_content(cls, value: Any) -> Any:
        if isinstance(value, dict) and "lion_class" in value.get("metadata", {}):
            return Element.from_dict(value)
        return value

    # ==================== Lifecycle Methods ====================

    def _has_real_field(self, name: str) -> bool:
        """Check if a real Pydantic model field exists on this instance."""
        return name in self.__class__.model_fields

    def touch(self, by: str | None = None) -> None:
        """Update timestamps, version, and content hash per config; no-op if node_config is None."""
        config = self.node_config
        if config is None:
            return

        if config.track_updated_at:
            ts = now_utc().isoformat()
            if self._has_real_field("updated_at"):
                self.updated_at = ts
            else:
                self.metadata["updated_at"] = ts

        if by is not None:
            if (
                config.track_created_by
                and self._has_real_field("created_by")
                and not getattr(self, "created_by", None)
            ):
                self.created_by = str(by)
            self.metadata["updated_by"] = str(by)

        if config.versioning:
            if self._has_real_field("version"):
                self.version = (self.version or 0) + 1
            else:
                self.metadata["version"] = self.metadata.get("version", 0) + 1

        if config.content_hashing:
            self.rehash()

    def soft_delete(self, by: str | None = None) -> None:
        """Mark as deleted (reversible); raises RuntimeError if soft_delete not enabled in config."""
        config = self.node_config
        if config is None or not config.soft_delete:
            raise RuntimeError(
                f"{self.__class__.__name__} does not support soft_delete. "
                "Enable with NodeConfig(soft_delete=True)."
            )

        ts = now_utc().isoformat()

        if self._has_real_field("is_deleted"):
            self.is_deleted = True
        else:
            self.metadata["is_deleted"] = True

        if self._has_real_field("deleted_at"):
            self.deleted_at = ts
        else:
            self.metadata["deleted_at"] = ts

        if by is not None:
            self.metadata["deleted_by"] = str(by)

        self.touch(by)

    def restore(self, by: str | None = None) -> None:
        """Undelete a soft-deleted node; raises RuntimeError if soft_delete not enabled in config."""
        config = self.node_config
        if config is None or not config.soft_delete:
            raise RuntimeError(
                f"{self.__class__.__name__} does not support restore. "
                "Enable with NodeConfig(soft_delete=True)."
            )

        if self._has_real_field("is_deleted"):
            self.is_deleted = False
        else:
            self.metadata["is_deleted"] = False

        if self._has_real_field("deleted_at"):
            self.deleted_at = None
        else:
            self.metadata.pop("deleted_at", None)

        self.metadata.pop("deleted_by", None)
        self.touch(by)

    def rehash(self) -> str | None:
        """Recompute and store SHA-256 content hash; returns hash string or None if disabled."""
        config = self.node_config
        if config is None or not config.content_hashing:
            return None

        from lionagi.ln import compute_hash

        new_hash = compute_hash(self.content, none_as_valid=True)
        if self._has_real_field("content_hash"):
            self.content_hash = new_hash
        else:
            self.metadata["content_hash"] = new_hash
        return new_hash


def _registry_holder(owner: type) -> type | None:
    """The class whose async registry ``owner`` uses, or ``None`` when no class has one.

    That is the first class in ``owner``'s MRO holding a registry of its own, as
    ``AsyncAdaptable._areg`` resolves it. It never calls ``_areg``: that would give a
    subclass a registry of its own now, so it no longer saw the one ``Node`` holds.
    """
    for klass in owner.__mro__:
        if klass.__dict__.get("_async_registry") is not None:
            return klass
    return None


def _has_postgres_adapter(owner: type) -> bool:
    """Whether ``owner`` already finds an async adapter under ``lionagi_async_pg``."""
    holder = _registry_holder(owner)
    if holder is None:
        return False
    try:
        holder.__dict__["_async_registry"].get(_POSTGRES_ADAPTER_KEY)
    except AdapterNotFoundError:
        return False
    return True


def _ensure_postgres_adapter(owner: type | None = None) -> None:
    """Register the async PostgreSQL adapter (key ``lionagi_async_pg``) on first use.

    ``owner`` is the class whose adapter is about to be used, ``Node`` when not given. When
    it already finds an adapter under the key, registered by the caller on it or on a class
    it inherits adapters from, nothing is registered and nothing is warned.

    Otherwise the adapter is built by ``lionhub.integrations.postgres_adapter`` and
    registered where ``owner`` will look it up: on ``Node``, or, when ``owner`` uses an async
    registry that a class below ``Node`` holds of its own, in that registry, which ``Node``
    does not share. Either way a ``DeprecationWarning`` at the caller of ``adapt_to_async`` or
    ``adapt_from_async`` names the class to register the adapter on: lionagi 2.0.0 registers
    nothing on first use.
    When sqlalchemy or asyncpg is missing this raises the ``ImportError`` that names the
    ``postgres`` extra, and when lionhub is not installed it raises the same error, chained
    to the ``ModuleNotFoundError``. Any other failure to import or build the adapter
    propagates. The adapter is recorded as registered only once it is, so a call after a
    failure tries again.
    """
    owner = Node if owner is None else owner
    holder = _registry_holder(owner)
    # A registry that ``Node`` itself resolves, its own or one it inherits, is the one the
    # flag below speaks for; a registry held below ``Node`` is checked every time.
    shared = holder is None or holder in Node.__mro__
    if shared and getattr(Node, "_postgres_adapter_checked", False):
        return
    if _has_postgres_adapter(owner):
        return
    from lionagi.adapters._utils import check_async_postgres_available, postgres_extra_error

    available = check_async_postgres_available()
    if available is not True:
        raise available
    try:
        # The core's one import of the hub in this package, until 2.0 (ADR-0136 Amendment 10).
        from lionhub.integrations.postgres_adapter import create_lionagi_async_postgres_adapter
    except ModuleNotFoundError as exc:
        if exc.name != "lionhub":
            raise
        raise postgres_extra_error() from exc
    target = Node if shared else holder
    target.register_async_adapter(create_lionagi_async_postgres_adapter())
    if shared:
        Node._postgres_adapter_checked = True
    name = target.__name__
    warnings.warn(
        f"{name} registered the {_POSTGRES_ADAPTER_KEY} adapter automatically on its first "
        f"use. lionagi {REMOVAL_RELEASE} no longer does: register it before using the key, "
        f"with {name}.register_async_adapter(create_lionagi_async_postgres_adapter()) and "
        "create_lionagi_async_postgres_adapter imported from "
        f"lionhub.integrations.postgres_adapter. {HUB_STAYS}",
        DeprecationWarning,
        stacklevel=3,
    )


if not _ADAPTER_REGISTERED:
    from lionagi.adapters.json_ import JsonAdapter
    from lionagi.adapters.toml_ import TomlAdapter

    Node.register_adapter(JsonAdapter)
    Node.register_adapter(TomlAdapter)

    # PostgreSQL adapter registration is now lazy - only loaded when needed
    # Call _ensure_postgres_adapter() in methods that actually use async adapters

    _ADAPTER_REGISTERED = True

Node = Node

__all__ = ("Node",)

# File: lionagi/protocols/graph/node.py
