# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Earlier limits, progress, loop delays and external interruption."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import httpx
import pytest

from lionagi._errors import TimeoutError as LionTimeoutError
from lionagi._provider_errors import WorkerLivenessError
from lionagi.operations.run.run import _stream_with_liveness
from lionagi.service import _http_attempts


class _Stream:
    calls = 0
    chunks = 0

    def __init__(self, case):
        self.case = case

    async def create_event(self):
        self.calls += 1
        return SimpleNamespace(metadata={})

    async def stream(self, **kwargs):
        if self.case == "provider_limit":
            raise TimeoutError("provider failed before the watchdog")
        if self.case == "idle":
            yield "partial"
        if self.case == "progress":
            for i in range(300):
                if i > 1:  # two at once: progress is seen however slowly the machine gets on
                    await asyncio.sleep(0.01)
                self.chunks += 1
                yield "secret"
        else:
            await asyncio.sleep(3)
        raise AssertionError("test safety limit reached")


@pytest.mark.parametrize("case", ["first_output", "idle", "provider_limit", "run_timeout"])
async def test_earliest_limit_keeps_its_identity(case):
    from lionhub.orchestration.flow._deadline import _bounded_flow

    model = _Stream(case)
    env = SimpleNamespace(_run_manifest={})
    total = asyncio.get_running_loop().time() + 0.05 if case == "run_timeout" else None
    error = WorkerLivenessError if case in ("first_output", "idle") else TimeoutError
    with pytest.raises(error):
        async with _bounded_flow(env, 5, 0) as run:
            with run.assignment("a"):
                async for _ in _stream_with_liveness(model, {}, total, 0.1, [], idle_timeout=0.05):
                    pass
    rows = env._run_manifest["flow_deadline"]["attempts"][1:]
    assert model.calls == len(rows) == (2 if case == "first_output" else 1)
    for i, row in enumerate(rows, 1):
        assert row == dict(
            phase="setup", operation="a", kind="stream", attempt=i, outcome="failed", limit=case
        )


@pytest.mark.parametrize("case", ["silent", "progress"])
async def test_one_timer_despite_silence_or_progress(case):
    from lionhub.orchestration.flow._deadline import _bounded_flow

    model = _Stream(case)
    env = SimpleNamespace(_run_manifest={})
    with pytest.raises(LionTimeoutError):
        async with _bounded_flow(env, 0.15, 0.15) as run:
            run.enter("worker")
            with run.assignment("worker-id"):
                async for _ in _stream_with_liveness(model, {}, None, None, []):
                    pass
    result = env._run_manifest["flow_deadline"]
    assert result["limit"] == "B" and result["phase"] == "worker"
    assert model.calls == 1 and (model.chunks > 1) == (case == "progress")
    assert 0.299 <= result["decision_seconds"] < 3
    assert "secret" not in repr(result)
    assert [r["kind"] for r in result["attempts"]] == ["assignment", "stream"]
    assert all(r["outcome"] == "unknown" and r["limit"] == "B" for r in result["attempts"])


async def test_http_sends_are_counted_and_do_not_inherit_other_workers():
    from lionhub.orchestration.flow._deadline import _bounded_flow

    async def send():
        await asyncio.sleep(0)
        raise httpx.ReadTimeout("private detail")

    env = SimpleNamespace(_run_manifest={})
    async with _bounded_flow(env, 5, 0) as run:

        async def worker(name, count):
            with run.assignment(name):
                for _ in range(count):
                    with pytest.raises(httpx.ReadTimeout):
                        await _http_attempts._request(object(), send)

        await asyncio.gather(worker("a", 1), worker("b", 2))
    result = env._run_manifest["flow_deadline"]
    rows = [r for r in result["attempts"] if r["kind"] == "http"]
    assert sorted((r["operation"], r["attempt"]) for r in rows) == [("a", 1), ("b", 1), ("b", 2)]
    assert all(r["limit"] == "provider_limit" for r in rows)
    assert "private detail" not in repr(result)


@pytest.mark.parametrize("exc", [KeyboardInterrupt, asyncio.CancelledError])
async def test_external_interruption_keeps_its_identity(exc):
    from lionhub.orchestration.flow._deadline import _bounded_flow

    env = SimpleNamespace(_run_manifest={})
    with pytest.raises(exc):
        async with _bounded_flow(env, 60, 0) as run:
            with run.assignment("external"):
                raise exc()
    result = env._run_manifest["flow_deadline"]
    assert result["external_stop"] == exc.__name__
    assert "limit" not in result and result["attempts"][0]["limit"] is None


@pytest.mark.parametrize(("grace", "late"), [(0, True), (1, False)])
async def test_result_at_admission_deadline_without_giving_timer_a_turn(monkeypatch, grace, late):
    from lionhub.orchestration.flow import _deadline

    now = [10.0]
    monkeypatch.setattr(_deadline, "_current_time", lambda: now[0])
    env = SimpleNamespace(_run_manifest={})

    async def work():
        async with _deadline._bounded_flow(env, 10, grace) as run:
            with run.assignment("first"):
                now[0] = run.deadline

    if late:
        with pytest.raises(LionTimeoutError):
            await work()
    else:
        await work()
    (row,) = env._run_manifest["flow_deadline"]["attempts"]
    assert row["outcome"] == ("unknown" if late else "completed")
    assert row["limit"] == ("B" if late else None)


@pytest.mark.parametrize("failed", [True, False])
async def test_cleanup_uses_the_original_budget_and_keeps_an_earlier_failure(monkeypatch, failed):
    from lionagi.service._admission_notice import _flow_attempt
    from lionhub.orchestration.flow import _deadline

    now = [100.0]
    monkeypatch.setattr(_deadline, "_current_time", lambda: now[0])
    env = SimpleNamespace(_run_manifest={})
    with pytest.raises(_deadline._FlowDeadlineError if failed else LionTimeoutError):
        async with _deadline._bounded_flow(env, 10, 2) as run:
            run.enter("planner")
            now[0] += 8
            run.enter("worker")
            with run.assignment("task"):
                try:
                    with _flow_attempt("provider"):
                        now[0] += 3
                        if failed:
                            raise TimeoutError("private detail")
                finally:
                    now[0] += 1
                    run.check()

    report = env._run_manifest["flow_deadline"]
    assert report["decision_seconds"] == 12
    outer, call = report["attempts"]
    assert outer["limit"] == "B" and outer["outcome"] == "unknown"
    assert call["outcome"] == ("failed" if failed else "completed")
    assert call["limit"] == ("provider_limit" if failed else None)
    assert "private detail" not in repr(report)


@pytest.mark.parametrize("case", ["body", "nested", "clock"])
async def test_failure_at_cutoff_keeps_its_cause_and_the_frozen_decision(monkeypatch, case):
    from lionagi.service._admission_notice import _flow_attempt
    from lionhub.orchestration.flow import _deadline
    from lionhub.orchestration.job import classify_exception

    now = [100.0]
    monkeypatch.setattr(_deadline, "_current_time", lambda: now[0])
    env = SimpleNamespace(_run_manifest={})
    error = TypeError("private detail") if case == "body" else OSError("private detail")
    with pytest.raises(_deadline._FlowDeadlineError) as caught:
        async with _deadline._bounded_flow(env, 10, 2) as run:
            if case == "body":
                now[0] = run.cutoff
                run.expire()
                raise error
            with run.assignment("task"), _flow_attempt("provider"):
                now[0] = run.cutoff
                if case == "nested":
                    run.expire()
                raise error

    assert caught.value.__cause__ is error
    assert classify_exception(caught.value) == "failed"
    report = env._run_manifest["flow_deadline"]
    assert report["limit"] == "B" and report["decision_seconds"] == 12
    kinds = ["phase"] if case == "body" else ["assignment", "provider"]
    assert [r["kind"] for r in report["attempts"]] == kinds
    assert all(r["limit"] == "B" and r["outcome"] == "unknown" for r in report["attempts"])
    assert "private detail" not in repr(report) + str(caught.value)
    assert not hasattr(env, "_flow_wait")
