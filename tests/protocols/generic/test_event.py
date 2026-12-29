from datetime import UTC, datetime

import pytest

from lionagi.ln.types import Unset
from lionagi.protocols.generic import element as element_mod
from lionagi.protocols.generic.event import EventStatus, Execution


def test_event_status_enum():
    assert EventStatus.PENDING == "pending"
    assert EventStatus.PROCESSING == "processing"
    assert EventStatus.COMPLETED == "completed"
    assert EventStatus.FAILED == "failed"


def test_execution_initialization():
    execution = Execution()
    assert execution.status == EventStatus.PENDING
    assert execution.duration is Unset
    assert execution.response is None
    assert execution.error is None


def test_execution_str_representation():
    execution = Execution(
        duration=1.23,
        response="test",
        status=EventStatus.COMPLETED,
        error=None,
    )
    assert "Execution(status=completed" in str(execution)
    assert "duration=1.23" in str(execution)
    assert "response=test" in str(execution)
