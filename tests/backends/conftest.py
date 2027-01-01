"""The backends' tests: a test that builds an `Actor` takes a fresh store in memory."""

import pytest

from lionagi.runtime import InMemoryRunStore


@pytest.fixture
def store():
    """A fresh store in memory for a test that builds an `Actor`."""
    return InMemoryRunStore()
