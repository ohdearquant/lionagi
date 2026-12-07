# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Bounded repair of a version 2 written graph through the flow command (ADR-0069
Amendment 6 H5, H9).

A flow node with ``remediate`` runs, for each item, the check file, then while the check
rejects and attempts remain a repair and the check again, all in the item's one workspace.
Each repair is started by a selector that reads the check before it, and the item's loop
node reports how the loop ended; the item's row on its flow node's report is that result.
The check here is one command node counting its own runs in the item's workspace and
exiting with the item's ``codes`` at that count; a repair notes itself there too.

The Seatbelt policy is replaced by none except in the arm marked ``seatbelt``.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from lionagi.operations.flow import (
    GATE_REASON_CODE_KEY,
    GATE_VERDICT_KEY,
    GATE_VERDICT_REJECT,
)
from lionagi.session.branch import Branch
from lionhub.orchestration.flow import graph as graph_module
from lionhub.orchestration.flow.checkpoint import CHILD_FLOWS_FILENAME, FlowResumeError
from lionhub.orchestration.flow.command import scope_workspace_path
from lionhub.orchestration.flow.graph import check_graph_commands, check_graph_seeds
from lionhub.serve.cli.orchestrate import flow as flow_module
from lionhub.tools import _seatbelt

from ....orchestration.flow.test_command_policy import seatbelt as seatbelt  # noqa: F401
from .test_flow_command_nodes import _dead_group
from .test_flow_written_graph import runtime as runtime  # noqa: F401 -- fixture
from .test_flow_written_graph_flow_nodes import (
    _checkpoint,
    _env,
    _file,
    _given,
    _graph,
    _node,
    _run,
    _statuses,
)

pytestmark = pytest.mark.skipif(os.name != "posix", reason="process groups are POSIX")

# Counts the checks run before it in the item's workspace, notes itself, and exits with the
# item's code at that count (the last code once the count passes the list).
_CHECK = (
    "import json, os, sys\n"
    "document = json.load(open(os.environ['FLOW_INPUT_FILE']))\n"
    "codes = document['inputs']['codes']\n"
    "try:\n"
    "    with open('checks.txt') as done:\n"
    "        runs = len(done.read().split())\n"
    "except FileNotFoundError:\n"
    "    runs = 0\n"
    "with open('checks.txt', 'a') as done:\n"
    "    done.write(f'{runs}\\n')\n"
    "print('check', runs)\n"
    "sys.exit(codes[min(runs, len(codes) - 1)])\n"
)

# Keeps its input file, notes itself in the item's workspace and, where the workspace holds
# the seeded test, makes that test pass.
_REPAIR = (
    "import os, shutil\n"
    "output = os.path.join(os.environ['FLOW_OUTPUT_DIR'], 'seen.json')\n"
    "shutil.copyfile(os.environ['FLOW_INPUT_FILE'], output)\n"
    "with open('repairs.txt', 'a') as made:\n"
    "    made.write('command\\n')\n"
    "if os.path.exists('test_it.py'):\n"
    "    with open('test_it.py') as test:\n"
    "        text = test.read()\n"
    "    with open('test_it.py', 'w') as test:\n"
    "        test.write(text.replace('1 + 1 == 3', '1 + 1 == 2'))\n"
)

_REPAIR_NODE = re.compile(r"^(?P<scope>.+)/R\d+/[^/]+$")


@pytest.fixture
def commands(tmp_path: Path, monkeypatch) -> dict[str, list[str]]:
    """A host that approves the check, the repair command and a test file run in the item's
    workspace, under the host's own policy."""
    home = tmp_path / "home"
    settings = home / ".lionagi" / "settings.yaml"
    settings.parent.mkdir(parents=True)
    approved = {"test": [sys.executable, "test_it.py"]}
    for name, script in (("check", _CHECK), ("repair", _REPAIR)):
        path = tmp_path / f"{name}.py"
        path.write_text(script)
        approved[name] = [sys.executable, str(path)]
    entries = [{"argv": argv} for argv in approved.values()]
    settings.write_text(json.dumps({"flow_commands": entries}))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setenv("LIONAGI_HOME", str(settings.parent))
    return approved


@pytest.fixture
def approved(commands: dict[str, list[str]], monkeypatch) -> dict[str, list[str]]:
    """The approved commands, on a host that builds no Seatbelt policy."""
    monkeypatch.setattr(_seatbelt, "seatbelt_available", lambda: True)
    monkeypatch.setattr(
        _seatbelt.SeatbeltPolicy, "for_command", classmethod(lambda cls, *a, **k: None)
    )
    return commands


def _workers(env, monkeypatch, *, fail: str | None = None) -> dict[str, list]:
    """Each worker answers with its name. A repair's worker first notes itself in its
    item's workspace; *fail* then fails."""
    seen: dict[str, list] = {}

    async def operate(self, *, instruction=None, context=None, **kwargs):
        name = self.name
        seen.setdefault(name, []).append(context)
        repair = _REPAIR_NODE.match(name)
        if repair is not None:
            workspace = scope_workspace_path(env.run.state_root, repair["scope"])
            with (workspace / "repairs.txt").open("a") as made:
                made.write(f"{name}\n")
        if name == fail:
            raise RuntimeError(f"{name} failed")
        return f"{name} output"

    monkeypatch.setattr(Branch, "operate", operate)
    return seen


def _item(item_id: str, codes: list[int], needs: list[str] | None = None) -> dict:
    return {"id": item_id, "needs": needs or [], "inputs": {"codes": codes}}


def _command(node_id: str, argv: list[str], needs: list[str] | None = None) -> dict:
    command = {"argv": argv, "deadline_seconds": 30}
    return {"id": node_id, "needs": needs or [], "command": command}


def _source(
    tmp_path: Path,
    commands: dict[str, list[str]],
    items: list[dict],
    *,
    attempts: int = 2,
    reject: list[int] | None = None,
    check: str = "check",
    repair: str = "agent",
    seed: Path | None = None,
    prep: bool = False,
):
    """``start``, then ``F`` checking each item with the command ``t`` (the approved
    *check*, after an agent node ``prep`` when *prep*) and repairing it with ``fix``, an
    agent node or, with *repair* ``"command"``, the repair command; then ``z``, which needs
    F."""
    if prep:
        checks = [_node("prep"), _command("t", commands[check], needs=["prep"])]
    else:
        checks = [_command("t", commands[check])]
    checked = _file(tmp_path, "check.json", checks, "t")
    fix = _command("fix", commands["repair"]) if repair == "command" else _node("fix")
    repair_file = _file(tmp_path, "repair.json", [fix], output="fix")
    remediate: dict = {"flow": repair_file, "max_attempts": attempts}
    if reject is not None:
        remediate["reject_exit_codes"] = reject
    flow_node = {"id": "F", "needs": [], "flow": checked, "remediate": remediate, "items": items}
    if seed is not None:
        flow_node["seed"] = str(seed)
    source = check_graph_commands(_graph(tmp_path, flow_node))
    return check_graph_seeds(source) if seed is not None else source


def _lines(env, item: str, name: str) -> list[str]:
    path = scope_workspace_path(env.run.state_root, f"F/{item}") / name
    return path.read_text().split() if path.exists() else []


def _trace(row: dict) -> list[tuple]:
    return [
        (phase["phase"], phase.get("attempt"), phase["state"], phase["execution"])
        for phase in row["loop"]["phases"]
    ]


def _phase(row: dict, name: str) -> dict:
    return next(phase for phase in row["loop"]["phases"] if phase["phase"] == name)


def _row_is_the_loop_result(checkpoint: dict, item: str) -> dict:
    """The loop node's result, after asserting the item's row on F's report carries it."""
    loop = checkpoint["ops"][f"F/{item}/loop"]["response"]
    row = checkpoint["ops"]["F"]["response"][item]
    assert {key: row[key] for key in flow_module._LOOP_ROW_KEYS} == loop
    return loop


def _loop_statuses(item: str, after_g0: str, *, selected: int, attempts: int = 2) -> dict:
    """The statuses of item *item*'s loop nodes when *selected* repairs ran and each check
    after them completed, the check before them ending *after_g0*."""
    statuses = {f"F/{item}/G0/t": after_g0}
    for k in range(1, attempts + 1):
        ran = k <= selected
        statuses[f"F/{item}/select-R{k}"] = "completed" if k <= selected + 1 else "skipped"
        statuses[f"F/{item}/R{k}/fix"] = "completed" if ran else "skipped"
        statuses[f"F/{item}/G{k}/t"] = "completed" if ran else "skipped"
    return statuses


@pytest.mark.asyncio
async def test_a_check_rejected_at_every_attempt_ends_its_item_loop_exhausted(
    tmp_path, monkeypatch, runtime, approved
):
    """L12: two attempts, every check rejects."""
    env, _, _ = _env(tmp_path, monkeypatch)
    seen = _workers(env, monkeypatch)
    source = _source(tmp_path, approved, [_item("x", [1])])

    await _run(env, source)

    checkpoint = _checkpoint(env.run.checkpoint_path)
    assert _statuses(checkpoint) == {
        "start": "completed",
        **_loop_statuses("x", "completed", selected=2),
        "F/x/loop": "failed",
        "F": "failed",
        "z": "skipped",
    }
    assert _lines(env, "x", "checks.txt") == ["0", "1", "2"]
    assert _lines(env, "x", "repairs.txt") == ["F/x/R1/fix", "F/x/R2/fix"]
    ops = checkpoint["ops"]
    loop = _row_is_the_loop_result(checkpoint, "x")
    assert (loop["status"], loop["reason"], loop["output"], loop["failed"]) == (
        "failed",
        "loop.exhausted",
        None,
        ["F/x/G2/t"],
    )
    assert (loop["loop"]["max_attempts"], loop["loop"]["repairs_started"]) == (2, 2)
    assert _trace(loop) == [
        ("G0", None, "rejected", 1),
        ("R1", 1, "completed", 1),
        ("G1", 1, "rejected", 1),
        ("R2", 2, "completed", 1),
        ("G2", 2, "rejected", 1),
    ]
    # A rejecting check's node completed with its result whole, which its phase carries.
    for phase in ("G0", "G1", "G2"):
        result = ops[f"F/x/{phase}/t"]["response"]
        assert (result["status"], result["exit_code"], result["signal"]) == ("failed", 1, None)
        assert _phase(loop, phase)["result"] == result
    # Each repair receives its attempt and the result of the check before it, as recorded.
    for k, before in ((1, "G0"), (2, "G1")):
        expected = {
            "item": {"codes": [1]},
            "attempt": k,
            "max_attempts": 2,
            "check": ops[f"F/x/{before}/t"]["response"],
        }
        assert ops[f"F/x/R{k}/fix"]["inputs"] == expected
        assert _given(seen[f"F/x/R{k}/fix"][0], "inputs") == expected
    assert ops["F/x/select-R2"]["response"] == {
        GATE_VERDICT_KEY: "pass",
        "check": "F/x/G1/t",
        "verdict": "rejected",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("codes", "passed"),
    [([0], "G0"), ([1, 0], "G1")],
    ids=["first-check-passes", "check-passes-after-a-repair"],
)
async def test_a_check_that_passes_completes_its_item_and_starts_no_later_repair(
    tmp_path, monkeypatch, runtime, approved, codes, passed
):
    env, _, _ = _env(tmp_path, monkeypatch)
    seen = _workers(env, monkeypatch)
    source = _source(tmp_path, approved, [_item("x", codes)])

    await _run(env, source)

    checkpoint = _checkpoint(env.run.checkpoint_path)
    repairs = int(passed[1:])
    assert _statuses(checkpoint) == {
        "start": "completed",
        **_loop_statuses("x", "completed", selected=repairs),
        "F/x/loop": "completed",
        "F": "completed",
        "z": "completed",
    }
    assert set(seen) == {"start", *(f"F/x/R{k}/fix" for k in range(1, repairs + 1)), "z"}
    ops = checkpoint["ops"]
    loop = _row_is_the_loop_result(checkpoint, "x")
    passing = ops[f"F/x/{passed}/t"]["response"]
    assert (passing["status"], passing["exit_code"]) == ("completed", 0)
    assert (loop["status"], loop["reason"], loop["output"], loop["failed"]) == (
        "completed",
        None,
        passing,
        [],
    )
    states = ["rejected", "completed"] * repairs + ["passed"]
    states += ["not_selected"] * (5 - len(states))
    assert [phase["state"] for phase in loop["loop"]["phases"]] == states
    assert loop["loop"]["repairs_started"] == repairs
    # The selector after the passing check rejects as a gate under its own code, and the
    # run records no gate rejection for it.
    assert ops[f"F/x/select-R{repairs + 1}"]["response"] == {
        GATE_VERDICT_KEY: GATE_VERDICT_REJECT,
        GATE_REASON_CODE_KEY: "not_selected",
        "check": f"F/x/{passed}/t",
        "verdict": "passed",
    }
    assert not getattr(env, "_gate_rejected_evidence", None)
    assert checkpoint["ops"]["F"]["response"]["x"]["status"] == "completed"


@pytest.mark.asyncio
async def test_an_exit_status_the_loop_lists_is_a_rejection_and_repairs(
    tmp_path, monkeypatch, runtime, approved
):
    env, _, _ = _env(tmp_path, monkeypatch)
    _workers(env, monkeypatch)
    source = _source(tmp_path, approved, [_item("x", [101, 0])], attempts=1, reject=[101])

    await _run(env, source)

    loop = _row_is_the_loop_result(_checkpoint(env.run.checkpoint_path), "x")
    assert loop["status"] == "completed"
    assert _trace(loop) == [
        ("G0", None, "rejected", 1),
        ("R1", 1, "completed", 1),
        ("G1", 1, "passed", 1),
    ]
    assert _phase(loop, "G0")["result"]["exit_code"] == 101


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reject", "codes"),
    [(None, [2]), ([101], [1])],
    ids=["exit-2-under-the-default", "exit-1-under-101"],
)
async def test_a_check_exiting_with_an_unlisted_status_ends_the_loop_in_error(
    tmp_path, monkeypatch, runtime, approved, reject, codes
):
    env, _, _ = _env(tmp_path, monkeypatch)
    seen = _workers(env, monkeypatch)
    source = _source(tmp_path, approved, [_item("x", codes)], reject=reject)

    await _run(env, source)

    checkpoint = _checkpoint(env.run.checkpoint_path)
    assert _statuses(checkpoint) == {
        "start": "completed",
        **_loop_statuses("x", "failed", selected=0),
        "F/x/select-R1": "skipped",
        "F/x/loop": "failed",
        "F": "failed",
        "z": "skipped",
    }
    assert set(seen) == {"start"}
    loop = _row_is_the_loop_result(checkpoint, "x")
    assert (loop["status"], loop["reason"], loop["failed"]) == ("failed", "failed", ["F/x/G0/t"])
    assert [phase["state"] for phase in loop["loop"]["phases"]] == ["error"] + ["pending"] * 4
    result = checkpoint["ops"]["F/x/G0/t"]["response"]
    assert (result["status"], result["exit_code"]) == ("failed", codes[0])
    assert _phase(loop, "G0")["result"] == result
    assert loop["loop"]["repairs_started"] == 0


@pytest.mark.asyncio
async def test_a_failed_repair_ends_the_loop_and_its_check_never_runs(
    tmp_path, monkeypatch, runtime, approved
):
    env, _, _ = _env(tmp_path, monkeypatch)
    _workers(env, monkeypatch, fail="F/x/R1/fix")
    source = _source(tmp_path, approved, [_item("x", [1, 0])])

    await _run(env, source)

    checkpoint = _checkpoint(env.run.checkpoint_path)
    statuses = _statuses(checkpoint)
    assert (statuses["F/x/R1/fix"], statuses["F/x/G1/t"], statuses["F/x/loop"]) == (
        "failed",
        "skipped",
        "failed",
    )
    assert _lines(env, "x", "checks.txt") == ["0"]
    loop = _row_is_the_loop_result(checkpoint, "x")
    assert (loop["status"], loop["failed"]) == ("failed", ["F/x/R1/fix"])
    assert [phase["state"] for phase in loop["loop"]["phases"]] == [
        "rejected",
        "failed",
        "pending",
        "pending",
        "pending",
    ]
    assert loop["loop"]["repairs_started"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("codes", "repaired"),
    [([0], "completed"), ([1, 0], "completed"), ([1], "failed")],
    ids=["first-check-passes", "check-passes-after-a-repair", "loop-exhausted"],
)
async def test_an_item_needing_a_repaired_item_waits_for_how_its_loop_ended(
    tmp_path, monkeypatch, runtime, approved, codes, repaired
):
    env, _, _ = _env(tmp_path, monkeypatch)
    _workers(env, monkeypatch)
    items = [_item("x", codes), _item("y", [0], needs=["x"])]
    source = _source(tmp_path, approved, items, attempts=1)

    await _run(env, source)

    checkpoint = _checkpoint(env.run.checkpoint_path)
    statuses = _statuses(checkpoint)
    assert statuses["F/x/loop"] == repaired
    loop = _row_is_the_loop_result(checkpoint, "y")
    if repaired == "completed":
        assert statuses["F/y/G0/t"] == "completed"
        assert (loop["status"], _lines(env, "y", "checks.txt")) == ("completed", ["0"])
    else:
        assert {node: statuses[node] for node in statuses if node.startswith("F/y/")} == {
            **_loop_statuses("y", "skipped", selected=0, attempts=1),
            "F/y/select-R1": "skipped",
            "F/y/loop": "failed",
        }
        assert (loop["status"], loop["reason"], loop["failed"]) == (
            "skipped",
            "upstream_failed",
            ["F/x/loop"],
        )
        assert not scope_workspace_path(env.run.state_root, "F/y").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("codes", "status"),
    [([1], "failed"), ([1, 0], "completed")],
    ids=["loop-exhausted", "check-passes-after-a-repair"],
)
async def test_a_repaired_item_s_manifest_row_and_event_carry_its_loop_trace(
    tmp_path, monkeypatch, runtime, approved, codes, status
):
    """H5, H8: the item's checkpoint row, its row in ``child-flows.json`` and its terminal
    event each carry the loop node's trace."""
    env, _, _ = _env(tmp_path, monkeypatch)
    _workers(env, monkeypatch)
    source = _source(tmp_path, approved, [_item("x", codes)])

    await _run(env, source)

    checkpoint = _checkpoint(env.run.checkpoint_path)
    loop = _row_is_the_loop_result(checkpoint, "x")
    assert loop["status"] == status
    row = checkpoint["items"]["F/x"]
    assert {key: row[key] for key in flow_module._LOOP_ROW_KEYS} == loop
    manifest = json.loads((env.run.state_root / CHILD_FLOWS_FILENAME).read_text())
    assert manifest["items"] == [row]
    [event] = checkpoint["item_events"]
    assert (event["payload"]["status"], event["payload"]["reason_code"]) == (
        loop["status"],
        loop["reason"],
    )
    assert event["payload"]["item"]["loop"] == loop["loop"]


@pytest.mark.parametrize(
    ("entry", "reason"),
    [({"status": "failed", "response": {"error": "boom"}}, "failed"), ({}, "pending")],
    ids=["ended-without-a-report", "never-ended"],
)
def test_an_item_whose_loop_node_kept_no_report_fails_under_how_it_ended(entry, reason):
    assert flow_module._loop_row(entry) == {
        "status": "failed",
        "reason": reason,
        "output": None,
        "failed": [],
        "loop": None,
    }


@pytest.mark.parametrize("codes", [[0], [256], []], ids=["zero", "over-255", "none"])
def test_a_plan_entry_listing_an_exit_status_no_process_has_is_not_resumed(
    tmp_path, approved, codes
):
    """A resume reads the codes a check's and a loop node's entries list back from the plan,
    and trusts an entry only where each is an exit status from 1 to 255."""
    source = _source(tmp_path, approved, [_item("x", [1])])
    entries = dict(zip(source.plan()[1], source.node_entries(), strict=True))
    check, loop = entries["F/x/G0/t"], entries["F/x/loop"]
    broken_check = {**check, "verdict": {"reject_exit_codes": codes}}
    broken_loop = {**loop, "loop": {**loop["loop"], "reject_exit_codes": codes}}

    assert [
        flow_module._valid_expansion(each) for each in (check, loop, broken_check, broken_loop)
    ] == [True, True, False, False]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("entry", "verdict"),
    [
        (None, {"reject_exit_codes": [1]}),
        ({"status": "completed", "response": "unreadable"}, {"reject_exit_codes": [1]}),
        ({"status": "completed", "response": {"exit_code": 1}}, {"reject_exit_codes": [1]}),
        (
            {"status": "completed", "response": {"status": "failed", "exit_code": 2}},
            {"reject_exit_codes": [1]},
        ),
        ({"status": "completed", "response": {"status": "failed", "exit_code": 1}}, None),
    ],
    ids=["no-entry", "not-a-result", "no-status", "unlisted-exit", "no-verdict"],
)
async def test_a_selector_that_reads_no_rejection_starts_no_repair(entry, verdict):
    """A repair changes the item's workspace, so its selector lets it start only on a
    rejection it read under the loop's codes; on anything else it raises."""
    ops = {} if entry is None else {"F/x/G0/t": entry}
    env = SimpleNamespace(command_checkpoint=SimpleNamespace(ops=ops))
    selector = flow_module._selector_operation(env)

    with pytest.raises(RuntimeError, match="so it starts no repair"):
        await selector(selector_node="F/x/select-R1", check="F/x/G0/t", verdict=verdict)


async def _first_run(tmp_path, monkeypatch, source, *, fail: str | None = None):
    with monkeypatch.context() as first:
        env, _, _ = _env(tmp_path, first)
        _workers(env, first, fail=fail)
        await _run(env, source)
    return env, _checkpoint(env.run.checkpoint_path)


async def _resume(tmp_path, monkeypatch, env, checkpoint, **kwargs):
    warnings: list[str] = []
    monkeypatch.setattr(flow_module, "_warn", warnings.append)
    resumed, _, _ = _env(tmp_path, monkeypatch, workspace=env.command_workspace)
    seen = _workers(resumed, monkeypatch)
    resumed.run.checkpoint_path = tmp_path / "resumed.json"
    # What the flow command does with the checkpoint's records before the run (H6). It also
    # writes them into the resumed run's own config, which this inner run is not given, so a
    # resume of a resume takes them from the run it resumes.
    records = checkpoint["config"].get("scope_workspaces", env.scope_workspaces)
    resumed.scope_workspaces = dict(records)
    await _run(resumed, kwargs.pop("source"), resume_checkpoint=checkpoint, **kwargs)
    return resumed, seen, warnings, _checkpoint(resumed.run.checkpoint_path)


@pytest.mark.asyncio
async def test_retry_failed_runs_a_check_that_ended_in_error_again_and_the_loop_goes_on(
    tmp_path, monkeypatch, runtime, approved
):
    source = _source(tmp_path, approved, [_item("x", [2, 1, 0])], prep=True)
    env, checkpoint = await _first_run(tmp_path, monkeypatch, source)
    assert checkpoint["ops"]["F/x/G0/t"]["status"] == "failed"

    resumed, seen, warnings, after = await _resume(
        tmp_path, monkeypatch, env, checkpoint, source=source, retry_failed=True
    )

    assert warnings == []
    # The check's first node completed and is not run again; its phase shows the highest
    # execution of its nodes.
    assert set(seen) == {"F/x/R1/fix", "F/x/G1/prep", "z"}
    assert after["ops"]["F/x/G0/prep"]["execution"] == 1
    assert _lines(resumed, "x", "checks.txt") == ["0", "1", "2"]
    loop = _row_is_the_loop_result(after, "x")
    assert loop["status"] == "completed"
    assert _trace(loop)[:3] == [
        ("G0", None, "rejected", 2),
        ("R1", 1, "completed", 1),
        ("G1", 1, "passed", 1),
    ]
    assert after["ops"]["z"]["status"] == "completed"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("fail", "why"),
    [
        (None, "every check rejected (loop.exhausted)"),
        ("F/x/R1/fix", "a repair of it ended without completing"),
    ],
    ids=["loop-exhausted", "repair-failed"],
)
async def test_retry_failed_holds_a_loop_that_is_final_and_says_so_once(
    tmp_path, monkeypatch, runtime, approved, fail, why
):
    source = _source(tmp_path, approved, [_item("x", [1])], attempts=1)
    env, checkpoint = await _first_run(tmp_path, monkeypatch, source, fail=fail)
    checks = _lines(env, "x", "checks.txt")

    resumed, seen, warnings, after = await _resume(
        tmp_path, monkeypatch, env, checkpoint, source=source, retry_failed=True
    )

    assert warnings == [
        f"--retry-failed does not reopen the repair loop of item 'F/x': {why}. A loop that "
        "ended so is final and a repair that ended is never run again; start a fresh run "
        "to repair it again."
    ]
    assert seen == {}, "a held repair, or what needs the held loop, ran again"
    assert _lines(resumed, "x", "checks.txt") == checks
    statuses = _statuses(after)
    assert (statuses["F/x/loop"], statuses["F"], statuses["z"]) == ("failed", "failed", "skipped")
    assert after["ops"]["F/x/loop"]["response"] == checkpoint["ops"]["F/x/loop"]["response"]


@pytest.mark.asyncio
async def test_a_repair_interrupted_while_it_ran_runs_again_with_the_inputs_it_was_given(
    tmp_path, monkeypatch, runtime, approved
):
    """F4: the run was killed while R1's worker ran, after its start was written."""
    source = _source(tmp_path, approved, [_item("x", [1, 0])])
    env, checkpoint = await _first_run(tmp_path, monkeypatch, source)
    ops = checkpoint["ops"]
    recorded = {**ops["F/x/R1/fix"]["inputs"], "recorded": True}
    ops["F/x/R1/fix"] = {
        "agent_id": "F/x/R1/fix",
        "status": "started",
        "response": None,
        "execution": 1,
        "inputs": recorded,
    }
    for node in ("F/x/G1/t", "F/x/select-R2", "F/x/R2/fix", "F/x/G2/t", "F/x/loop", "F", "z"):
        del ops[node]
    # Nothing after R1's start ran, so the check after it left nothing behind; what R1
    # did to the workspace stays.
    shutil.rmtree(env.run.state_root / "commands" / "F" / "x" / "G1")
    shutil.rmtree(env.run.agent_artifact_dir("F/x/G1/t"))
    (scope_workspace_path(env.run.state_root, "F/x") / "checks.txt").write_text("0\n")

    resumed, seen, warnings, after = await _resume(
        tmp_path, monkeypatch, env, checkpoint, source=source
    )

    assert warnings == []
    assert _statuses(after) == {
        "start": "completed",
        **_loop_statuses("x", "completed", selected=1),
        "F/x/loop": "completed",
        "F": "completed",
        "z": "completed",
    }
    assert set(seen) == {"F/x/R1/fix", "z"}
    # It works on the tree the interrupted attempt left, with the inputs written at its start.
    assert _given(seen["F/x/R1/fix"][0], "inputs") == recorded
    assert _lines(resumed, "x", "repairs.txt") == ["F/x/R1/fix", "F/x/R1/fix"]
    assert _lines(resumed, "x", "checks.txt") == ["0", "1"]
    assert (after["ops"]["F/x/R1/fix"]["execution"], after["ops"]["F/x/R1/fix"]["inputs"]) == (
        2,
        recorded,
    )
    loop = _row_is_the_loop_result(after, "x")
    assert loop["status"] == "completed"
    assert loop["loop"]["repairs_started"] == 1
    assert _trace(loop)[:3] == [
        ("G0", None, "rejected", 1),
        ("R1", 1, "completed", 2),
        ("G1", 1, "passed", 1),
    ]


@pytest.mark.asyncio
async def test_a_run_stopped_after_a_repair_and_resumed_twice_checks_once_and_repairs_no_more(
    tmp_path, monkeypatch, runtime, approved
):
    """L14: the run was killed after R1 ended and before G1 started."""
    source = _source(tmp_path, approved, [_item("x", [1, 0])])
    env, checkpoint = await _first_run(tmp_path, monkeypatch, source)
    for node in ("F/x/G1/t", "F/x/select-R2", "F/x/R2/fix", "F/x/G2/t", "F/x/loop", "F", "z"):
        del checkpoint["ops"][node]
    shutil.rmtree(env.run.state_root / "commands" / "F" / "x" / "G1")
    shutil.rmtree(env.run.agent_artifact_dir("F/x/G1/t"))
    (scope_workspace_path(env.run.state_root, "F/x") / "checks.txt").write_text("0\n")

    resumed, seen, _, after = await _resume(tmp_path, monkeypatch, env, checkpoint, source=source)
    again, seen_again, _, final = await _resume(
        tmp_path, monkeypatch, resumed, after, source=source
    )

    assert (set(seen), seen_again) == ({"z"}, {})
    assert _lines(again, "x", "repairs.txt") == ["F/x/R1/fix"]
    assert _lines(again, "x", "checks.txt") == ["0", "1"]
    loop = _row_is_the_loop_result(final, "x")
    assert (loop["status"], loop["loop"]["repairs_started"]) == ("completed", 1)
    assert _trace(loop)[:3] == [
        ("G0", None, "rejected", 1),
        ("R1", 1, "completed", 1),
        ("G1", 1, "passed", 1),
    ]


@pytest.mark.asyncio
async def test_a_command_repair_interrupted_while_it_ran_ends_its_loop(
    tmp_path, monkeypatch, runtime, approved
):
    """F4: the run was killed while R1's command ran; it is found started and its group
    gone."""
    source = _source(tmp_path, approved, [_item("x", [1, 0])], attempts=1, repair="command")
    env, checkpoint = await _first_run(tmp_path, monkeypatch, source)
    ops = checkpoint["ops"]
    ops["F/x/R1/fix"] = {
        "agent_id": "F/x/R1/fix",
        "status": "started",
        "response": None,
        "execution": 1,
        "group": _dead_group(),
        "inputs": ops["F/x/R1/fix"]["inputs"],
    }
    for node in ("F/x/G1/t", "F/x/loop", "F", "z"):
        del ops[node]
    shutil.rmtree(env.run.state_root / "commands" / "F" / "x" / "G1")
    shutil.rmtree(env.run.agent_artifact_dir("F/x/G1/t"))
    (scope_workspace_path(env.run.state_root, "F/x") / "checks.txt").write_text("0\n")

    with pytest.raises(FlowResumeError, match=r"\[F/x/R1/fix\] as uncertain"):
        await _resume(tmp_path, monkeypatch, env, checkpoint, source=source)
    resumed, seen, warnings, after = await _resume(
        tmp_path, monkeypatch, env, checkpoint, source=source, retry_failed=True
    )

    assert warnings == [
        "--retry-failed does not reopen the repair loop of item 'F/x': a repair of it ended "
        "without completing. A loop that ended so is final and a repair that ended is never "
        "run again; start a fresh run to repair it again."
    ]
    assert seen == {}
    assert _lines(resumed, "x", "repairs.txt") == ["command"], "the repair ran again"
    assert _lines(resumed, "x", "checks.txt") == ["0"], "the check after it ran"
    statuses = _statuses(after)
    assert (statuses["F/x/R1/fix"], statuses["F/x/G1/t"], statuses["F/x/loop"]) == (
        "uncertain",
        "skipped",
        "failed",
    )
    loop = _row_is_the_loop_result(after, "x")
    assert (loop["status"], loop["failed"]) == ("failed", ["F/x/R1/fix"])
    assert [phase["state"] for phase in loop["loop"]["phases"]] == [
        "rejected",
        "failed",
        "pending",
    ]
    assert loop["loop"]["repairs_started"] == 1


async def _seeded_test_repaired(tmp_path, monkeypatch, commands, *, code, reject):
    """The seed holds a test that exits *code* until the repair command edits it. The
    check runs it in the item's workspace; one repair is allowed."""
    seed = tmp_path / "seed"
    seed.mkdir()
    (seed / "test_it.py").write_text(f"import sys\nsys.exit(0 if 1 + 1 == 3 else {code})\n")
    monkeypatch.setattr(graph_module, "_max_seed_total_bytes", lambda: 1 << 30)
    item = {"id": "x", "needs": [], "inputs": {}}
    source = _source(
        tmp_path,
        commands,
        [item],
        attempts=1,
        reject=reject,
        check="test",
        repair="command",
        seed=seed,
    )
    env, _, _ = _env(tmp_path, monkeypatch)
    _workers(env, monkeypatch)
    await _run(env, source)
    checkpoint = _checkpoint(env.run.checkpoint_path)

    loop = _row_is_the_loop_result(checkpoint, "x")
    first = checkpoint["ops"]["F/x/G0/t"]["response"]
    assert (first["status"], first["exit_code"]) == ("failed", code)
    test = scope_workspace_path(env.run.state_root, "F/x") / "test_it.py"
    if reject is None and code != 1:
        assert (loop["status"], loop["failed"]) == ("failed", ["F/x/G0/t"])
        assert [phase["state"] for phase in loop["loop"]["phases"]] == [
            "error",
            "pending",
            "pending",
        ]
        assert "1 + 1 == 3" in test.read_text()
        return
    assert (loop["status"], loop["loop"]["repairs_started"]) == ("completed", 1)
    assert _trace(loop) == [
        ("G0", None, "rejected", 1),
        ("R1", 1, "completed", 1),
        ("G1", 1, "passed", 1),
    ]
    assert "1 + 1 == 2" in test.read_text()
    # The repair command read its attempt and the first check's result from its input file.
    kept = {a["name"]: a for a in checkpoint["ops"]["F/x/R1/fix"]["artifacts"]}
    assert json.loads(Path(kept["seen.json"]["path"]).read_text()) == {
        "inputs": {"item": {}, "attempt": 1, "max_attempts": 1, "check": first},
        "results": {},
    }
    assert checkpoint["ops"]["z"]["status"] == "completed"


_SEEDED = pytest.mark.parametrize(
    ("code", "reject"),
    [(1, None), (101, [101]), (101, None)],
    ids=["exit-1-rejects", "exit-101-listed-rejects", "exit-101-unlisted-is-an-error"],
)


@pytest.mark.asyncio
@_SEEDED
async def test_a_seeded_test_that_fails_is_repaired_by_a_command_and_then_passes(
    tmp_path, monkeypatch, runtime, approved, code, reject
):
    await _seeded_test_repaired(tmp_path, monkeypatch, approved, code=code, reject=reject)


@pytest.mark.seatbelt
@pytest.mark.asyncio
@_SEEDED
async def test_a_seeded_test_is_repaired_and_passes_under_the_seatbelt_policy(
    tmp_path, monkeypatch, runtime, commands, seatbelt, code, reject
):
    await _seeded_test_repaired(tmp_path, monkeypatch, commands, code=code, reject=reject)
