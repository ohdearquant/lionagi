# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""A resumed flow hands its workers the files earlier runs wrote.

An operation a checkpoint completed does not run again, so its files stay in the run
that wrote them. A resumed run points the workers downstream of it at that run's
directory, names it read-only in the worker's prompt, and refuses to start when the
directory is gone or when it cannot tell which earlier run holds the files.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
import shutil
from pathlib import Path

import pytest

import lionhub.orchestration.flow.checkpoint as checkpoint_mod
import lionhub.orchestration.runs as runs_mod
from lionagi.session.branch import Branch
from lionhub.orchestration.flow.checkpoint import FlowResumeError
from lionhub.orchestration.flow.graph import load_graph
from lionhub.orchestration.runs import RunDir
from lionhub.serve.cli.orchestrate import flow as flow_module
from tests._checkpoint_test_support import temp_db_path as temp_db_path

_EARLIER = re.compile(r"step \d+ \((\w+)\): (\S+)/ \(earlier run, read-only\)")


class _Workers:
    """Stands in for every worker of the flow.

    Each call records the earlier-run directories its instructions pointed it at and
    what each held at that moment, then writes one file in its own run's directory.
    A call for an operation named in ``park`` waits forever instead, so the test can
    interrupt the run there.
    """

    def __init__(self) -> None:
        self.envs: list = []
        self.calls: list[str] = []
        self.instructions: dict[str, str] = {}
        self.upstream: dict[str, dict[str, tuple[str, list[str]]]] = {}
        self.park: set[str] = set()
        self.parked = asyncio.Event()

    async def operate(self, branch: Branch, context) -> str:
        name = branch.name
        self.calls.append(name)
        text = str(context)
        self.instructions[name] = text
        self.upstream[name] = {
            dep: (path, sorted(entry.name for entry in Path(path).iterdir()))
            for dep, path in _EARLIER.findall(text)
        }
        await branch.msgs.a_add_message(instruction=f"do {name}")
        if name in self.park:
            self.parked.set()
            await asyncio.Event().wait()
        own = self.envs[-1].run.agent_artifact_dir(name)
        own.mkdir(parents=True, exist_ok=True)
        (own / f"{name}.txt").write_text(f"{name} wrote this")
        await branch.msgs.a_add_message(assistant_response=f"{name} output")
        return f"{name} output"


@pytest.fixture
def workers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, temp_db_path: Path) -> _Workers:
    stand_in = _Workers()
    runs_root = tmp_path / "runs"
    monkeypatch.setattr(runs_mod, "RUNS_ROOT", runs_root)
    monkeypatch.setattr(checkpoint_mod, "RUNS_ROOT", runs_root)

    async def operate(branch, *, instruction=None, context=None, **kwargs):
        return await stand_in.operate(branch, context)

    monkeypatch.setattr(Branch, "operate", operate)
    real_setup = flow_module.setup_orchestration

    async def setup(*args, **kwargs):
        env = await real_setup(*args, **kwargs)
        stand_in.envs.append(env)
        return env

    monkeypatch.setattr(flow_module, "setup_orchestration", setup)
    return stand_in


def _start(tmp_path: Path):
    """A written graph: b reads a's files, c reads a's and b's."""
    path = tmp_path / "graph.json"
    path.write_text(
        json.dumps(
            {
                "nodes": [
                    {"id": "a", "agent": "worker", "prompt": "do a", "needs": []},
                    {"id": "b", "agent": "worker", "prompt": "do b", "needs": ["a"]},
                    {"id": "c", "agent": "worker", "prompt": "do c", "needs": ["a", "b"]},
                ]
            }
        )
    )
    return flow_module._run_flow(
        "codex/gpt-5.5",
        "",
        reactive_spec="off",
        no_mcp_config=True,
        graph_source=load_graph(str(path)),
    )


async def _interrupted(workers: _Workers, run, park: set[str]) -> RunDir:
    """Run until a worker parks on an operation in *park*, cancel the run, return its dir."""
    workers.park = set(park)
    workers.parked.clear()
    task = asyncio.ensure_future(run)
    parked = asyncio.ensure_future(workers.parked.wait())
    done, _ = await asyncio.wait({task, parked}, timeout=60, return_when=asyncio.FIRST_COMPLETED)
    assert parked in done, f"the run ended before reaching {sorted(park)}: {task}"
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    return workers.envs[-1].run


async def _finish(workers: _Workers, run_id: str) -> RunDir:
    workers.park = set()
    workers.calls.clear()
    await asyncio.wait_for(flow_module._resume_flow(run_id), timeout=60)
    return workers.envs[-1].run


@pytest.mark.asyncio
async def test_a_resumed_worker_reads_upstream_files_where_the_earlier_run_wrote_them(
    tmp_path: Path, workers: _Workers
):
    first = await _interrupted(workers, _start(tmp_path), park={"c"})

    resumed = await _finish(workers, first.run_id)

    assert workers.calls == ["c"]
    assert workers.upstream["c"] == {
        "a": (str(first.agent_artifact_dir("a")), ["a.txt"]),
        "b": (str(first.agent_artifact_dir("b")), ["b.txt"]),
    }
    assert "read them there and do not change them" in workers.instructions["c"]
    assert (resumed.agent_artifact_dir("c") / "c.txt").is_file()
    assert not (first.agent_artifact_dir("c") / "c.txt").exists()
    manifest = json.loads((Path(resumed.state_root) / "run.json").read_text())
    checkpoint = json.loads((Path(first.state_root) / "checkpoint.json").read_text())
    assert manifest["resumed_from_run"] == first.run_id
    assert manifest["resumed_from_session"] == checkpoint["session_id"]


@pytest.mark.asyncio
async def test_a_resume_of_a_resume_points_at_the_run_that_holds_each_operations_files(
    tmp_path: Path, workers: _Workers
):
    first = await _interrupted(workers, _start(tmp_path), park={"b"})
    second = await _interrupted(workers, flow_module._resume_flow(first.run_id), park={"c"})
    assert workers.upstream["b"] == {"a": (str(first.agent_artifact_dir("a")), ["a.txt"])}

    await _finish(workers, second.run_id)

    assert workers.calls == ["c"]
    assert workers.upstream["c"] == {
        "a": (str(first.agent_artifact_dir("a")), ["a.txt"]),
        "b": (str(second.agent_artifact_dir("b")), ["b.txt"]),
    }
    # The intermediate run never ran a, so its own directory for a holds nothing.
    assert not any(second.agent_artifact_dir("a").glob("*"))


@pytest.mark.asyncio
async def test_a_resume_refuses_before_any_worker_when_an_upstream_directory_is_gone(
    tmp_path: Path, workers: _Workers
):
    first = await _interrupted(workers, _start(tmp_path), park={"c"})
    shutil.rmtree(first.agent_artifact_dir("b"))
    workers.park = set()
    workers.calls.clear()

    with pytest.raises(FlowResumeError) as refused:
        await asyncio.wait_for(flow_module._resume_flow(first.run_id), timeout=60)

    assert workers.calls == []
    assert "operation b" in str(refused.value)
    assert str(first.agent_artifact_dir("b")) in str(refused.value)


def _forget_recorded_directories(run: RunDir) -> None:
    """Rewrite *run*'s checkpoint as a release from before ops recorded their directory."""
    path = Path(run.state_root) / "checkpoint.json"
    checkpoint = json.loads(path.read_text())
    for entry in checkpoint["ops"].values():
        entry.pop("artifact_dir", None)
    path.write_text(json.dumps(checkpoint))


def _forget_the_resume_link_in_run_json(run: RunDir) -> None:
    """Leave the session record as the only place that says *run* was a resume."""
    path = Path(run.state_root) / "run.json"
    manifest = json.loads(path.read_text())
    manifest.pop("resumed_from_run", None)
    manifest.pop("resumed_from_session", None)
    path.write_text(json.dumps(manifest))


@pytest.mark.asyncio
async def test_an_unrecorded_checkpoint_of_a_first_run_still_reads_that_runs_files(
    tmp_path: Path, workers: _Workers
):
    first = await _interrupted(workers, _start(tmp_path), park={"c"})
    _forget_recorded_directories(first)

    await _finish(workers, first.run_id)

    assert workers.calls == ["c"]
    assert workers.upstream["c"] == {
        "a": (str(first.agent_artifact_dir("a")), ["a.txt"]),
        "b": (str(first.agent_artifact_dir("b")), ["b.txt"]),
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("link", ["run.json", "session record"])
async def test_a_resume_of_a_resume_with_an_unrecorded_checkpoint_refuses(
    tmp_path: Path, workers: _Workers, link: str
):
    first = await _interrupted(workers, _start(tmp_path), park={"b"})
    second = await _interrupted(workers, flow_module._resume_flow(first.run_id), park={"c"})
    _forget_recorded_directories(second)
    if link == "session record":
        _forget_the_resume_link_in_run_json(second)
        first_checkpoint = json.loads((Path(first.state_root) / "checkpoint.json").read_text())
        earlier = first_checkpoint["session_id"]
    else:
        earlier = first.run_id
    workers.park = set()
    workers.calls.clear()

    with pytest.raises(FlowResumeError) as refused:
        await asyncio.wait_for(flow_module._resume_flow(second.run_id), timeout=60)

    assert workers.calls == []
    message = str(refused.value)
    assert f"run {second.run_id} was itself a resume of {earlier}" in message
    assert "operation(s) a, b" in message
    assert "Start a fresh run" in message


def _run_dir(tmp_path: Path, run_id: str) -> RunDir:
    return RunDir(
        run_id=run_id,
        state_root=tmp_path / run_id,
        artifact_root=tmp_path / run_id / "artifacts",
    )


def test_an_entry_without_a_recorded_directory_falls_back_to_the_resumed_run(tmp_path: Path):
    source = _run_dir(tmp_path, "run-1")
    elsewhere = tmp_path / "run-0" / "artifacts" / "b"

    dirs = flow_module._prior_artifact_dirs(
        {
            "a": {"agent_id": "a", "status": "completed", "response": "a"},
            "b": {"status": "completed", "artifact_dir": str(elsewhere)},
            "c": {"status": "failed", "artifact_dir": str(tmp_path / "c")},
        },
        source,
    )

    assert dirs == {"a": source.agent_artifact_dir("a"), "b": elsewhere}


def test_a_missing_directory_refuses_only_a_worker_that_will_run(tmp_path: Path):
    run = _run_dir(tmp_path, "run-2")
    gone = {"a": tmp_path / "run-1" / "artifacts" / "a"}

    note = flow_module._upstream_note(run, ["a", "b"], [0], gone, will_run=False)

    assert f"{gone['a']}/ (earlier run, read-only)" in note
    with pytest.raises(FlowResumeError, match="operation a"):
        flow_module._upstream_note(run, ["a", "b"], [0], gone, will_run=True)


def test_an_upstream_op_of_this_run_keeps_its_own_directory_and_no_read_only_note(
    tmp_path: Path,
):
    run = _run_dir(tmp_path, "run-3")

    note = flow_module._upstream_note(run, ["a", "b"], [0], {}, will_run=True)

    assert note == f" Upstream deps: step 1 (a): {run.agent_artifact_dir('a')}/."
