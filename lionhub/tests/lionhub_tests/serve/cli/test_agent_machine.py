# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""ADR-0106. Exercise foreground agent dispatch without a provider or store."""

import importlib
import json
import os
import subprocess
import sys
import textwrap
from types import SimpleNamespace

import pytest

import lionhub.serve.cli.agent as agent
from lionhub.orchestration.job import EXIT_CODE_BY_STATUS, mark_run_allocated
from lionhub.serve.cli import machine
from tests._job_test_support import _no_run_allocated as _no_run_allocated

from .test_machine_envelope import SOURCE_PATH, _one_object

main = importlib.import_module("lionhub.serve.cli.main").main
FIRST = "20260725T174200-1dae62"
LAST = "20260725T175010-97f334"
OLD = "20260724T175010-badcab"
PRIVATE = "private-prompt-7f8"
DETAIL = "private-record-9ff"
NOISE = "only-on-stderr-781"


def _row(status="completed", outcome="succeeded"):
    return machine.available(
        {
            "found": True,
            "status": status,
            "outcome": outcome,
            "terminal": outcome is not None,
            "reason_summary": DETAIL,
            "sessions": [{"id": DETAIL}],
        }
    )


def _one_leg(report):
    report.allocated(FIRST)
    report.settled(FIRST, "completed", False, None)


@pytest.fixture
def scenario(monkeypatch):
    script = SimpleNamespace(launch=_one_leg, row=_row(), calls=[], reads=[], error=None)

    async def run(model_str, prompt, *, _foreground=None, **options):
        script.calls.append((model_str, prompt, options))
        print(NOISE)
        script.launch(_foreground)
        if script.error:
            raise script.error
        # Deliberately inconsistent with the store in failure cases.
        return DETAIL, "claude_code", OLD, "completed", DETAIL

    def lifecycle(run_id):
        script.reads.append(run_id)
        print(NOISE)
        return {"run_id": run_id, "lifecycle": script.row}

    monkeypatch.setattr(agent, "_run_agent", run)
    monkeypatch.setattr(machine, "lifecycle_data", lifecycle)
    return script


def _invoke(capfd, *args):
    code = main(["agent", "--machine", *(args or ("claude", PRIVATE))])
    captured = capfd.readouterr()
    for hidden in (NOISE, DETAIL, PRIVATE, OLD):
        assert hidden not in captured.out
    envelope = _one_object(captured.out)
    assert set(envelope) == {"contract_version", "ok", "data", "error"}
    assert type(envelope["contract_version"]) is int and envelope["contract_version"] == 1
    return code, envelope


def _answer(status, outcome, *, last=FIRST, earlier=()):
    return {
        "contract_version": 1,
        "ok": True,
        "error": None,
        "data": {
            "run_id": last,
            "earlier_run_ids": list(earlier),
            "status": status,
            "terminal": outcome is not None,
            "outcome": outcome,
        },
    }


def _refusal(envelope, reason, *, last=FIRST, earlier=()):
    assert envelope["ok"] is False and envelope["data"] is None
    assert envelope["error"]["kind"] == "unavailable"
    assert envelope["error"]["detail"] == {
        "run_id": last,
        "earlier_run_ids": list(earlier),
        "reason_code": reason,
    }


@pytest.mark.parametrize(
    "status, outcome, expected",
    [
        ("completed", "succeeded", 0),
        ("failed", "failed", 1),
        ("completed_empty", "failed", 1),
        ("timed_out", "failed", 124),
        ("aborted", "cancelled", 130),
        ("cancelled", "cancelled", 143),
        ("future_terminal", "failed", 1),
    ],
)
def test_terminal_result_and_exit_come_from_the_governing_lifecycle_row(
    scenario, capfd, status, outcome, expected
):
    # Another writer can win the terminal race after this process chose "completed".
    scenario.row = _row(status, outcome)
    code, result = _invoke(capfd)
    assert len(scenario.calls) == 1 and scenario.reads == [FIRST]
    assert result == _answer(status, outcome)
    assert code == expected


@pytest.mark.parametrize("status, expected", sorted(EXIT_CODE_BY_STATUS.items()))
def test_every_mapped_terminal_exit(scenario, capfd, status, expected):
    outcome = (
        "succeeded"
        if status == "completed"
        else ("cancelled" if status in {"aborted", "cancelled"} else "failed")
    )
    scenario.row = _row(status, outcome)
    assert _invoke(capfd) == (expected, _answer(status, outcome))


@pytest.mark.parametrize(
    "case", ["active", "lost", "terminal", "no_receipt", "other_id", "store_error", "deferred"]
)
def test_one_running_row_requires_a_decision_for_this_leg(scenario, capfd, case):
    def launch(report):
        report.allocated(FIRST)
        if case == "deferred":
            report.continuing()
            report.allocated(LAST)
            return
        if case != "no_receipt":
            report.settled(
                OLD if case == "other_id" else FIRST,
                "completed" if case in {"lost", "terminal"} else "running",
                case in {"lost", "store_error"},
                {"status": "completed", "reason_code": DETAIL} if case == "lost" else None,
            )

    scenario.launch = launch
    scenario.row = _row("running", None)
    code, result = _invoke(capfd)
    assert code == 0 and len(scenario.calls) == 1
    if case == "active":
        assert result == _answer("running", None)
    elif case == "deferred":
        _refusal(result, "ambiguous", last=LAST, earlier=(FIRST,))
    else:
        _refusal(result, "terminal_write_lost" if case == "lost" else "ambiguous")


@pytest.mark.parametrize(
    "row, why",
    [
        (machine.available({"found": False}), "missing"),
        (machine.unavailable(machine.REASON_NOT_FOUND, DETAIL), "missing"),
        (machine.unavailable(machine.REASON_UNREADABLE, DETAIL), "unreadable"),
        (_row(), "terminal_write_lost"),
    ],
)
@pytest.mark.parametrize("lost", [False, True])
def test_lost_writes_precede_stale_data_and_read_errors(scenario, capfd, row, why, lost):
    def launch(report):
        report.allocated(FIRST)
        report.continuing()
        report.allocated(LAST)
        report.settled(
            LAST,
            "completed",
            lost,
            {"status": "completed", "reason_code": DETAIL} if lost else None,
        )

    scenario.launch = launch
    scenario.row = row
    code, result = _invoke(capfd)
    assert code == 0 and len(scenario.calls) == 1
    assert scenario.reads == ([] if lost else [LAST])
    if not lost and why == "terminal_write_lost":
        assert result == _answer("completed", "succeeded", last=LAST, earlier=(FIRST,))
    else:
        _refusal(result, "terminal_write_lost" if lost else why, last=LAST, earlier=(FIRST,))


def test_manual_resume_interleaving_and_the_literal_boundary(scenario, capfd):
    assert _invoke(capfd, "claude", "--verbose", PRIVATE) == (0, _answer("completed", "succeeded"))
    model, prompt, options = scenario.calls.pop()
    assert (model, prompt, options["verbose"]) == ("claude", PRIVATE, True)
    assert _invoke(capfd, "-r", OLD, "--", "--machine") == (0, _answer("completed", "succeeded"))
    model, prompt, options = scenario.calls.pop()
    assert (model, prompt, options["resume"]) == (None, "--machine", OLD)
    assert scenario.reads == [FIRST, FIRST]


@pytest.mark.parametrize(
    "args",
    [
        ("status", "any-session"),
        ("--list-profiles",),
        ("--help",),
        ("-h",),
        ("--detach", "claude", PRIVATE),
        ("--not-a-real-flag", PRIVATE),
        ("claude", "--prompt", PRIVATE, PRIVATE),
        ("claude", PRIVATE, "--image", "/no-such-dir/image.png"),
        ("claude", PRIVATE, "--form", "/no-such-dir/form.json"),
        ("claude", "x" * (agent.MAX_SPEC_PROMPT_CHARS + 1)),
        (PRIVATE,),
        (),
    ],
    ids=[
        "status",
        "profiles",
        "help",
        "short-help",
        "detached",
        "unknown",
        "two-prompts",
        "image",
        "form",
        "too-long",
        "no-model",
        "empty",
    ],
)
def test_preflight_has_no_run_and_emits_one_refusal(scenario, capfd, args):
    code = main(["agent", "--machine", *args])
    output = capfd.readouterr()
    assert code == 0 and not scenario.calls and not scenario.reads
    envelope = _one_object(output.out)
    assert envelope["ok"] is False and envelope["data"] is None
    assert envelope["error"]["kind"] == "invalid_input"
    assert (
        "run_id" not in output.out
        and PRIVATE not in output.out
        and "/no-such-dir" not in output.out
    )


@pytest.mark.parametrize("phase", ["before", "after"])
def test_a_failed_continuation_cannot_use_the_prior_success(scenario, capfd, phase):
    def continuation(report):
        _one_leg(report)
        report.continuing()
        if phase == "after":
            report.allocated(LAST)
        raise RuntimeError(DETAIL)

    scenario.launch = continuation
    if phase == "after":
        scenario.row = machine.available({"found": False})
    code, result = _invoke(capfd)
    assert code == 0 and len(scenario.calls) == 1
    assert result["ok"] is False and result["data"] is None
    if phase == "after":
        _refusal(result, "missing", last=LAST, earlier=(FIRST,))
        assert scenario.reads == [LAST]
    else:
        assert result["error"]["kind"] == "internal"
        assert not scenario.reads
    detail = result["error"]["detail"]
    assert detail["run_id"] == (LAST if phase == "after" else FIRST)
    assert detail["earlier_run_ids"] == ([FIRST] if phase == "after" else [])
    assert FIRST not in scenario.reads


def test_multiple_turns_one_allocation_and_independent_invocations(scenario, capfd):
    def turns(report):
        report.allocated(LAST)
        print(NOISE)
        print(NOISE)
        report.settled(LAST, "completed", False, None)

    assert _invoke(capfd) == (0, _answer("completed", "succeeded"))
    scenario.launch = turns
    assert _invoke(capfd) == (0, _answer("completed", "succeeded", last=LAST))
    assert scenario.reads == [FIRST, LAST] and len(scenario.calls) == 2

    def missing(report):
        raise ModuleNotFoundError("missing test dependency", name="synthetic_dependency")

    scenario.launch = missing
    code, result = _invoke(capfd)
    assert code == 78 and len(scenario.calls) == 3
    assert result["error"]["kind"] == "unavailable"
    assert result["error"]["detail"] == {"exit_code": 78}
    assert scenario.reads == [FIRST, LAST]


@pytest.mark.parametrize("interrupt", [KeyboardInterrupt, agent.SigtermInterrupt])
def test_interrupt_before_allocation_is_one_handled_refusal(scenario, capfd, interrupt):
    def fail(report):
        raise interrupt(DETAIL)

    scenario.launch = fail
    code, envelope = _invoke(capfd)
    assert code == 0
    assert envelope["ok"] is False and envelope["data"] is None
    assert envelope["error"]["kind"] == "internal"
    assert envelope["error"].get("detail") is None
    assert len(scenario.calls) == 1 and not scenario.reads


def test_import_failure_after_allocation_keeps_the_id(scenario, capfd):
    def late(report):
        report.allocated(FIRST)
        mark_run_allocated()
        raise ModuleNotFoundError(DETAIL, name="synthetic_dependency")

    scenario.launch = late
    scenario.row = machine.unavailable(machine.REASON_UNREADABLE, DETAIL)
    code, result = _invoke(capfd)
    assert code == 0 and len(scenario.calls) == 1
    _refusal(result, "unreadable")


def test_partial_provider_text_does_not_control_the_machine_exit(scenario, capfd):
    from lionagi._provider_errors import ProviderError

    scenario.error = ProviderError(DETAIL)
    scenario.error.partial_text = PRIVATE
    scenario.row = _row("failed", "failed")
    assert _invoke(capfd) == (1, _answer("failed", "failed"))
    assert len(scenario.calls) == 1 and scenario.reads == [FIRST]


@pytest.mark.parametrize(
    "status, outcome, expected", [("completed", "succeeded", 0), ("timed_out", "failed", 124)]
)
def test_agent_subprocess_has_exactly_one_answer_despite_noisy_writers(
    tmp_path, status, outcome, expected
):
    program = textwrap.dedent("""
        import json, os, sys
        from lionhub.serve.cli import agent, machine
        from lionhub.serve.cli.main import main

        config = json.loads(sys.argv[1])
        calls=[]
        def noise(phase):
            print("py-"+phase,flush=True)
            os.write(1, ("fd-"+phase+chr(10)).encode())
        async def run(model, prompt, *, _foreground=None, **options):
            calls.append("call")
            noise("setup")
            _foreground.allocated(config["start"])
            _foreground.continuing()
            _foreground.allocated(config["last"])
            noise("provider")
            _foreground.settled(config["last"], config["status"],False,None)
            noise("cleanup")
            return config["private"],"fake",config["old"],"completed",None
        def read(run_id):
            calls.append(run_id)
            noise("store")
            return {"run_id":run_id,"lifecycle":config["row"]}
        agent._run_agent=run
        agent.current_run_id = lambda: config["old"]
        machine.lifecycle_data=read
        code=main(["agent","claude","--machine",config["private"]])
        if calls != ["call",config["last"]]:
            raise SystemExit(99)
        raise SystemExit(code)
    """)
    config = {
        "start": FIRST,
        "last": LAST,
        "old": OLD,
        "private": PRIVATE,
        "status": status,
        "row": _row(status, outcome),
    }
    child = subprocess.run(
        [sys.executable, "-c", program, json.dumps(config)],
        cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": SOURCE_PATH, "HOME": str(tmp_path)},
        text=True,
        capture_output=True,
        timeout=120,
    )
    assert child.returncode == expected, child.stderr
    assert _one_object(child.stdout) == _answer(status, outcome, last=LAST, earlier=(FIRST,))
    for phase in ("setup", "provider", "cleanup", "store"):
        assert f"py-{phase}" in child.stderr
        assert f"fd-{phase}" in child.stderr
