# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Opt-in process-environment fixtures shared across the three test trees."""

import sys
import time
from collections.abc import Iterator

import pytest


@pytest.fixture()
def non_utc_local_timezone(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    if not hasattr(time, "tzset"):
        pytest.skip("The non-UTC local-time regression requires tzset")
    try:
        with monkeypatch.context() as patch:
            patch.setenv("TZ", "Etc/GMT+7")
            time.tzset()
            yield
    finally:
        time.tzset()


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


@pytest.fixture(autouse=True)
def _disable_claude_mirror(monkeypatch):
    """Keep Studio's in-process mirror disabled for tests that need its settings."""
    import lionhub.serve.daemon.settings as daemon_settings

    monkeypatch.setattr(daemon_settings, "MIRROR_CLAUDE_ENABLED", False)


@pytest.fixture(autouse=True)
def _cleanup_fake_modules():
    before = set(sys.modules)
    yield
    for name in set(sys.modules) - before:
        del sys.modules[name]
