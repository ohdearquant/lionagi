# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Opt-in cancellation type for hook registry tests."""

import pytest

from tests.service.hooks.conftest import MyCancelled


@pytest.fixture(autouse=True)
def patch_cancel(monkeypatch):
    from lionagi.service.hooks import hook_registry

    monkeypatch.setattr(hook_registry, "get_cancelled_exc_class", lambda: MyCancelled)
