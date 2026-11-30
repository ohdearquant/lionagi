# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Store visibility for operator tests that supply their own read results."""

import pytest


@pytest.fixture(autouse=True)
def readable_store(monkeypatch):
    """Let read handlers reach the test's fake store results."""
    import lionhub.orchestration.state_store as state_store

    monkeypatch.setattr(state_store, "store_exists", lambda: True)
