# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Reading the model data a provider package keeps in its ``models.yaml``.

What a provider adapter knows about its vendor's models (context windows, effort
ceilings, the short names it expands, the model a bare spec runs) lives in a
``models.yaml`` file beside the adapter's code, so that a model the vendor ships
is an edit to that file rather than to the code. The file lists what is known;
it is never a list of what is allowed. A model it does not name is sent to the
provider exactly as the caller wrote it, and the provider decides whether the
model exists.

A file is read once per process. A file that is missing, does not parse, or
holds a value of the wrong type raises :class:`ModelDataError` naming the file
and the key, when the module that reads it is imported.
"""

from __future__ import annotations

import functools
from collections.abc import Mapping
from importlib import resources
from typing import Any

import yaml

__all__ = ("ModelDataError", "ProviderModels", "provider_models")

_FILE_NAME = "models.yaml"


class ModelDataError(ValueError):
    """A provider's ``models.yaml`` is missing, does not parse, or holds a malformed value."""


@functools.cache
def _read(package: str) -> Mapping[str, Any]:
    where = f"{package.replace('.', '/')}/{_FILE_NAME}"
    try:
        text = resources.files(package).joinpath(_FILE_NAME).read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise ModelDataError(f"{where}: file not found") from exc
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ModelDataError(f"{where}: {exc}") from exc
    if not isinstance(data, dict) or not all(isinstance(key, str) for key in data):
        raise ModelDataError(f"{where}: the top level must map provider names to sections")
    return data


class ProviderModels:
    """One mapping in a ``models.yaml``, read through accessors that check each value's type."""

    __slots__ = ("_data", "_where")

    def __init__(self, data: Mapping[str, Any], where: str) -> None:
        self._data = data
        self._where = where

    def invalid(self, key: str, reason: str) -> ModelDataError:
        """The error for a value under ``key`` that this section's reader cannot use."""
        return ModelDataError(f"{self._where}.{key}: {reason}")

    def _error(self, key: str, expected: str) -> ModelDataError:
        return self.invalid(key, f"expected {expected}")

    def _value(self, key: str, required: bool) -> Any:
        if key not in self._data:
            if required:
                raise self.invalid(key, "missing")
            return None
        return self._data[key]

    def section(self, key: str, *, required: bool = False) -> ProviderModels:
        """The mapping under ``key``; an absent or null optional key is an empty one.

        A required key that is present with a null value is refused like a malformed one.
        """
        value = self._value(key, required)
        if value is None:
            if required:
                raise self._error(key, "a mapping with string keys")
            value = {}
        if not isinstance(value, dict) or not all(isinstance(k, str) for k in value):
            raise self._error(key, "a mapping with string keys")
        return ProviderModels(value, f"{self._where}.{key}")

    def keys(self) -> tuple[str, ...]:
        return tuple(self._data)

    def string(self, key: str, *, required: bool = True) -> str | None:
        value = self._value(key, required)
        if value is None and not required:
            return None
        if not isinstance(value, str) or not value.strip():
            raise self._error(key, "a non-empty string")
        return value

    def strings(self, key: str, *, required: bool = False) -> tuple[str, ...]:
        value = self._value(key, required)
        if value is None:
            if required:
                raise self._error(key, "a list of non-empty strings")
            return ()
        if not isinstance(value, list) or not all(
            isinstance(item, str) and item.strip() for item in value
        ):
            raise self._error(key, "a list of non-empty strings")
        if len(set(value)) != len(value):
            raise self._error(key, "a list with no repeated entry")
        return tuple(value)

    def string_map(self, key: str, *, required: bool = False) -> dict[str, str]:
        value = self._value(key, required)
        if value is None:
            if required:
                raise self._error(key, "a mapping of non-empty strings to non-empty strings")
            return {}
        if not isinstance(value, dict) or not all(
            isinstance(k, str) and k.strip() and isinstance(v, str) and v.strip()
            for k, v in value.items()
        ):
            raise self._error(key, "a mapping of non-empty strings to non-empty strings")
        return dict(value)

    def records(self, key: str, *, required: bool = False) -> tuple[ProviderModels, ...]:
        """The list of mappings under ``key``, each read through its own accessors."""
        value = self._value(key, required)
        if value is None:
            if required:
                raise self._error(key, "a list of mappings with string keys")
            return ()
        if not isinstance(value, list) or not all(
            isinstance(item, dict) and all(isinstance(k, str) for k in item) for item in value
        ):
            raise self._error(key, "a list of mappings with string keys")
        return tuple(
            ProviderModels(item, f"{self._where}.{key}[{index}]")
            for index, item in enumerate(value)
        )

    def flag(self, key: str, *, default: bool = False) -> bool:
        value = self._value(key, False)
        if value is None:
            return default
        if not isinstance(value, bool):
            raise self._error(key, "true or false")
        return value

    def context_windows(self) -> dict[str, int]:
        """``context_windows``: model name to input-token limit, each a positive whole number."""
        value = self._value("context_windows", False)
        if value is None:
            return {}
        if not isinstance(value, dict):
            raise self._error("context_windows", "a mapping of model names to token counts")
        windows: dict[str, int] = {}
        for name, size in value.items():
            if not isinstance(name, str) or not name.strip():
                raise self._error("context_windows", "model names that are non-empty strings")
            if isinstance(size, bool) or not isinstance(size, int) or size <= 0:
                raise self._error(f"context_windows.{name}", "a positive whole number")
            windows[name] = size
        return windows


def provider_models(package: str, provider: str) -> ProviderModels:
    """The section for ``provider`` in the ``models.yaml`` of the package ``package``."""
    data = _read(package)
    where = f"{package.replace('.', '/')}/{_FILE_NAME}"
    return ProviderModels(data, where).section(provider, required=True)
