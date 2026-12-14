# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Isolate mutations in the endpoint registry tests."""

import pytest

from lionagi.service.connections.registry import EndpointRegistry


@pytest.fixture(autouse=True)
def _isolate_endpoint_registry():
    """Snapshot/restore registry state so test-only registrations never leak
    into other test files (mirrors the fixture in test_plugin_provider_consumer.py)."""
    EndpointRegistry._ensure_loaded()
    saved_entries = list(EndpointRegistry._entries)
    saved_loaded = EndpointRegistry._loaded
    saved_alias_owners = dict(EndpointRegistry._alias_owners)
    saved_sources = {
        key: sources.copy() for key, sources in EndpointRegistry._alias_sources.items()
    }
    yield
    EndpointRegistry._entries = saved_entries
    EndpointRegistry._loaded = saved_loaded
    EndpointRegistry._alias_owners = saved_alias_owners
    EndpointRegistry._alias_sources = saved_sources
