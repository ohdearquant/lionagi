# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Exercise the real runner with offline model, allocation and persistence fixtures."""

import argparse
import inspect
import json

import pytest

import lionhub.serve.cli.agent as agent
from tests._job_test_support import _no_run_allocated as _no_run_allocated

from ._agent_run_stubs import patch_run_allocation
from .test_agent_context_from import _wire_agent_stubs
from .test_agent_run_json_error import _snapshot_before_operate, _two_runs


class _Unused:
    def __bool__(self):
        raise AssertionError("observer return value used by the runner")


_UNUSED = _Unused()


class _Observer:
    def __init__(self):
        self.records = []

    def allocated(self, run_id):
        self.records.append(("allocated", run_id))
        return _UNUSED

    def continuing(self):
        self.records.append(("continuing",))
        return _UNUSED

    def settled(self, run_id, decision, store_error, lost_write):
        self.records.append(("settled", run_id, decision, store_error, lost_write))
        return _UNUSED


def test_observer_is_optional_and_keyword_only():
    parameter = inspect.signature(agent._run_agent).parameters["_foreground"]
    assert parameter.kind is inspect.Parameter.KEYWORD_ONLY
    assert parameter.default is None


def test_same_human_stdout_exit_and_stored_record_with_and_without_the_observer(
    monkeypatch, tmp_path, capfd
):
    _wire_agent_stubs(monkeypatch, tmp_path, operate_return="same answer")
    patch_run_allocation(monkeypatch, agent, tmp_path)
    # Isolate the branch hint, which contains a newly-generated ID on each launch.
    monkeypatch.setattr(agent, "hint", lambda *a, **kw: None)
    real = agent._run_agent
    observer = _Observer()
    selected = None
    records = []

    async def run(*args, **kwargs):
        if selected is not None:
            kwargs["_foreground"] = selected
        return await real(*args, **kwargs)

    async def teardown(ctx, *, status, exception, defer_terminal, **kwargs):
        record = {
            "run_id": "r",
            "status": status,
            "exception": exception,
            "deferred": defer_terminal,
        }
        path = tmp_path / f"record-{len(records)}.json"
        path.write_text(json.dumps(record))
        records.append(path)
        return status

    monkeypatch.setattr(agent, "_run_agent", run)
    monkeypatch.setattr(agent, "teardown_agent_persist", teardown)

    def launch():
        parser = argparse.ArgumentParser()
        agent.add_agent_subparser(parser.add_subparsers())
        capfd.readouterr()
        code = agent.run_agent(parser.parse_args(["agent", "claude/sonnet", "go"]))
        return (capfd.readouterr().out, code, records[-1].read_bytes())

    control = launch()
    assert observer.records == []
    selected = observer
    observed = launch()
    assert len(records) == 2 and control == observed
    stdout, code, stored = control
    assert "same answer" in stdout and code == 0
    assert json.loads(stored) == {
        "run_id": "r",
        "status": "completed",
        "exception": None,
        "deferred": False,
    }
    assert [entry[:2] for entry in observer.records] == [("allocated", "r"), ("settled", "r")]


@pytest.mark.asyncio
async def test_observer_exception_keeps_its_identity(monkeypatch, tmp_path):
    _wire_agent_stubs(monkeypatch, tmp_path, operate_return="unexpected")
    patch_run_allocation(monkeypatch, agent, tmp_path)
    error = RuntimeError("observer stopped")

    class Stop(_Observer):
        def allocated(self, run_id):
            raise error

    with pytest.raises(RuntimeError) as caught:
        await agent._run_agent("claude/sonnet", "go", _foreground=Stop())
    assert caught.value is error


@pytest.mark.asyncio
async def test_real_continuation_allocates_two_distinct_legs_in_order(monkeypatch, tmp_path):
    from lionagi import Branch

    _wire_agent_stubs(monkeypatch, tmp_path)
    turns = []

    async def operate(self, instruction=None, **kw):
        turns.append(instruction)
        if len(turns) == 1:
            raise TimeoutError("deadline")
        return "done"

    monkeypatch.setattr(Branch, "operate", operate)
    _snapshot_before_operate(monkeypatch)
    first, last = _two_runs(monkeypatch, tmp_path)
    observer = _Observer()
    result = await agent._run_agent(
        "claude/sonnet", "go", resume_on_timeout=True, _foreground=observer
    )
    assert len(turns) == 2 and result[3] == "completed"
    records = observer.records
    assert [item for item in records if item[0] != "settled"] == [
        ("allocated", first.run_id),
        ("continuing",),
        ("allocated", last.run_id),
    ]
    assert records[-1][:2] == ("settled", last.run_id)
    assert json.loads(first.manifest_path.read_text())["status"] == "timed_out"
    assert json.loads(last.manifest_path.read_text())["status"] == "completed"
