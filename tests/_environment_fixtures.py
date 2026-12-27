# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Opt-in process-environment fixtures shared across the three test trees."""

import pytest


@pytest.fixture(autouse=True)
def _registry_snapshot():
    """Restore the class registry after tests that register temporary subclasses."""
    from lionagi._class_registry import LION_CLASS_REGISTRY

    registry_snapshot = LION_CLASS_REGISTRY.copy()
    try:
        yield
    finally:
        LION_CLASS_REGISTRY.clear()
        LION_CLASS_REGISTRY.update(registry_snapshot)
