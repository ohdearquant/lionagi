# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Local launch-access state for Studio tests."""

import pytest


@pytest.fixture()
def fresh_launch(monkeypatch):
    """A process with no launch bearer and no codes yet."""
    import lionhub.serve.daemon.launch_access as launch_access

    monkeypatch.setattr(launch_access, "_bearer", None)
    monkeypatch.setattr(launch_access, "_codes", {})
    monkeypatch.setattr(launch_access, "_capabilities", {}, raising=False)
    monkeypatch.setattr(launch_access, "_launch_codes", {}, raising=False)
    monkeypatch.setattr(launch_access, "_launch_origins", set())
    return launch_access
