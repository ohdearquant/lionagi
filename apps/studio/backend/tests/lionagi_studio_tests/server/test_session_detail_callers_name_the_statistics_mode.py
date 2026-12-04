"""In-process readers of session detail name the statistics mode they need.

Session detail can leave out lifetime statistics (``stats="deferred"``). These readers
use ``message_stats`` or ``last_message_at`` from the detail, so each asks for
``stats="inline"`` by name and keeps those fields if the service default changes.
"""

from __future__ import annotations

from typing import Any

import pytest

from lionhub.serve.daemon.services import sessions


class _OneRecordedSession:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False

    async def get_sessions_for_run(self, _run_id):
        return [{"id": "session-1", "updated_at": 1.0}]


@pytest.fixture
def reads(monkeypatch) -> list[dict[str, Any]]:
    """Every session-detail read, as its keyword arguments; each read finds nothing."""
    calls: list[dict[str, Any]] = []

    async def record(session_id: str, **kwargs: Any) -> None:
        calls.append({"session_id": session_id, **kwargs})
        if kwargs.get("message_cursor") is not None:
            raise sessions.MessageCursorError("stale")
        return None

    monkeypatch.setattr(sessions, "get_session", record)
    return calls


@pytest.mark.asyncio
async def test_run_detail_asks_for_inline_statistics(reads):
    from lionhub.serve.daemon.services.runs import get_run

    assert await get_run("run-1") is None
    assert [call["stats"] for call in reads] == ["inline"]


@pytest.mark.asyncio
async def test_mcp_run_detail_asks_for_inline_statistics(reads, monkeypatch):
    from lionhub.serve.mcp import _run_detail

    monkeypatch.setattr("lionhub.state.db.StateDB", _OneRecordedSession)

    assert await _run_detail.build_run_detail("run-1") == {
        "detail_unavailable": "session_not_found"
    }
    assert [(call["session_id"], call["stats"]) for call in reads] == [("session-1", "inline")]


@pytest.mark.asyncio
async def test_operator_session_detail_asks_for_inline_statistics_on_both_reads(reads):
    from lionagi_studio.operator.application_mcp import session_detail

    result = await session_detail({"session_id": "session-1", "message_cursor": "old"})

    assert result == {"known": False, "source": "store"}
    assert [(call["message_cursor"], call["stats"]) for call in reads] == [
        ("old", "inline"),
        (None, "inline"),
    ]
