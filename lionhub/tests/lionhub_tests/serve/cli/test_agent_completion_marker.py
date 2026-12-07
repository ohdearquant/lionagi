# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""A completion marker continues a run at the turn-end boundary (ADR-0108 Amendment 3)."""

from __future__ import annotations

import argparse
import json
import os
import stat
import time
from pathlib import Path

import pytest

from lionagi._errors import ConfigurationError
from lionhub.orchestration import completion_marker as completion_marker_module
from lionhub.orchestration.completion_marker import (
    CLEARED,
    MARKER_READ_BYTES,
    MISSING,
    OUTSIDE,
    PRESENT,
    CompletionMarker,
    CompletionMarkerPresentError,
    check_marker,
    continuation_prompt,
    resolve_completion_marker,
)
from lionhub.orchestration.runs import resolve_run_reason
from lionhub.orchestration.spawn import AgentProfile, _parse_profile
from lionhub.state.reasons import RunReasons

from .test_agent_resume_on_timeout import _wire_agent_stubs

_MARK = "STATUS: PENDING"


def _flags(file=None, text=None, count=None) -> dict:
    return {"file": file, "text": text, "max_continuations": count}


# The settings


def test_no_file_and_no_profile_value_means_no_marker():
    assert resolve_completion_marker(_flags()) is None
    assert resolve_completion_marker(None, None) is None


def test_a_file_with_its_text_and_no_count_means_one_continuation():
    marker = resolve_completion_marker(_flags("out/report.md", _MARK))
    assert marker == CompletionMarker("out/report.md", _MARK, 1)


def test_a_flag_wins_over_the_profile_field_by_field():
    marker = resolve_completion_marker(
        _flags(count=0),
        {"file": "report.md", "text": _MARK, "max_continuations": 3},
        profile_name="role",
    )
    assert marker == CompletionMarker("report.md", _MARK, 0)


@pytest.mark.parametrize(
    ("flags", "profile_value", "fragment"),
    [
        (_flags(count=2), None, "no file is named"),
        (_flags("report.md"), None, "no text is named"),
        (_flags("/tmp/report.md", _MARK), None, "relative"),
        (_flags("C:\\report.md", _MARK), None, "relative"),
        (_flags("../report.md", _MARK), None, "'..'"),
        (_flags("out/../../report.md", _MARK), None, "'..'"),
        (_flags(".", _MARK), None, "names no file"),
        (_flags("report.md", "   "), None, "non-empty"),
        (_flags("report.md", "a\nb"), None, "one line"),
        (_flags("report.md", "x" * 201), None, "at most 200"),
        (_flags("report.md", _MARK, 6), None, "0 to 5"),
        (_flags("report.md", _MARK, -1), None, "0 to 5"),
        (_flags(), {"file": "report.md", "text": _MARK, "max_continuations": True}, "whole"),
        (_flags(), {"file": "report.md", "text": _MARK, "tries": 2}, "unknown keys: tries"),
        (_flags(), "report.md", "mapping"),
        (_flags(), {}, "no file is named"),
        (_flags(), {"file": None}, "no file is named"),
    ],
)
def test_settings_that_cannot_run_are_refused(flags, profile_value, fragment):
    with pytest.raises(ConfigurationError) as raised:
        resolve_completion_marker(flags, profile_value, profile_name="role")
    assert fragment in str(raised.value)


@pytest.mark.parametrize(
    ("file", "text", "fragment"),
    [
        ("report\x00.md", _MARK, "the file path holds '\\x00'"),
        ("report\n.md", _MARK, "the file path holds '\\n'"),
        ("report\x1b[2J.md", _MARK, "the file path holds '\\x1b'"),
        ("report\u202e.md", _MARK, "the file path holds '\\u202e'"),
        ("report\u2029.md", _MARK, "the file path holds '\\u2029'"),
        ("report.md", "STATUS:\tPENDING", "the text holds '\\t'"),
        ("report.md", "STATUS: \x1b[31mPENDING", "the text holds '\\x1b'"),
        ("report.md", "STATUS: \x7fPENDING", "the text holds '\\x7f'"),
        ("report.md", "STATUS: \u200bPENDING", "the text holds '\\u200b'"),
        ("report.md", "STATUS:\u2028PENDING", "the text holds '\\u2028'"),
        ("report.md", "STATUS: \ud800PENDING", "the text holds '\\ud800'"),
    ],
)
def test_a_control_format_surrogate_or_separator_character_is_refused(file, text, fragment):
    """Both values reach the terminal, the log and (the file) the continuation prompt."""
    for flags, profile_value in (
        (_flags(file, text), None),
        (_flags(), {"file": file, "text": text}),
    ):
        with pytest.raises(ConfigurationError) as raised:
            resolve_completion_marker(flags, profile_value, profile_name="role")
        assert fragment in str(raised.value)
        assert "no control, format or surrogate character" in str(raised.value)


def test_letters_marks_and_symbols_of_any_script_are_kept():
    file, text = (
        "rapports/r\u00e9sum\u00e9-\u62a5\u544a.md",
        "\u72b6\u6001\uff1a\u5f85\u5b9a \u00e9t\u00e9 \u2705",
    )
    marker = resolve_completion_marker(_flags(file, text))
    assert marker == CompletionMarker(file, text, 1)


def test_two_hundred_characters_and_five_continuations_are_allowed():
    marker = resolve_completion_marker(_flags("report.md", "x" * 200, 5))
    assert marker is not None and marker.max_continuations == 5


def test_the_profile_keeps_its_marker_out_of_extra_and_shows_it_in_the_roster():
    from lionhub.orchestration.spawn import profile_config

    profile = _parse_profile(
        "role",
        "---\nmodel: codex/gpt-5.5\ncompletion_marker:\n  file: report.md\n"
        f"  text: '{_MARK}'\n  max_continuations: 2\n---\nWork.\n",
    )
    expected = {"file": "report.md", "text": _MARK, "max_continuations": 2}
    assert profile.completion_marker == expected
    assert "completion_marker" not in profile.extra
    assert profile_config(profile)["completion_marker"] == expected
    assert "completion_marker" not in profile_config(_parse_profile("bare", "Work."))


# The check


def _marker(file="report.md", count=1) -> CompletionMarker:
    return CompletionMarker(file, _MARK, count)


def test_the_check_tells_the_four_states_apart(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    assert check_marker(_marker(), work) == MISSING
    (work / "report.md").write_text(f"# Report\n{_MARK}\n")
    assert check_marker(_marker(), work) == PRESENT
    (work / "report.md").write_text("# Report\nSTATUS: DONE\n")
    assert check_marker(_marker(), work) == CLEARED
    (tmp_path / "outside.md").write_text("STATUS: DONE\n")
    (work / "link.md").symlink_to(tmp_path / "outside.md")
    assert check_marker(_marker("link.md"), work) == OUTSIDE


def test_a_link_that_stays_inside_is_read_and_a_directory_or_loop_is_missing(tmp_path):
    (tmp_path / "real.md").write_text("done\n")
    (tmp_path / "inside.md").symlink_to(tmp_path / "real.md")
    assert check_marker(_marker("inside.md"), tmp_path) == CLEARED
    (tmp_path / "dir.md").mkdir()
    assert check_marker(_marker("dir.md"), tmp_path) == MISSING
    (tmp_path / "a.md").symlink_to(tmp_path / "b.md")
    (tmp_path / "b.md").symlink_to(tmp_path / "a.md")
    assert check_marker(_marker("a.md"), tmp_path) == MISSING
    (tmp_path / "here.md").symlink_to(tmp_path, target_is_directory=True)
    assert check_marker(_marker("here.md"), tmp_path) == MISSING


def _a_cleared_marker_beside_a_present_one(tmp_path) -> tuple[Path, Path]:
    work = tmp_path / "work"
    (work / "sub").mkdir(parents=True)
    (work / "sub" / "report.md").write_text("STATUS: DONE\n")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "report.md").write_text(f"{_MARK}\n")
    return work, outside


def _swap_once_before_an_open(monkeypatch, swap, before) -> list[str]:
    """Run *swap* once, just before the first ``os.open`` that *before* picks.

    *before* takes an open's path and its ``dir_fd``. Every other open passes untouched, so
    another open added to the check does not move the swap. Returns the path of the open the
    swap ran before, for the test to confirm the swap ran.
    """
    real_open = os.open
    ran: list[str] = []

    def open_after_the_swap(path, *args, **kwargs):
        if not ran and before(path, kwargs.get("dir_fd")):
            swap()
            ran.append(os.fspath(path))
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", open_after_the_swap)
    return ran


def _link_sub_to(work: Path, outside: Path):
    def swap() -> None:
        (work / "sub").rename(work / "sub-before")
        (work / "sub").symlink_to(outside, target_is_directory=True)

    return swap


@pytest.mark.skipif(
    not completion_marker_module._OPENS_BY_COMPONENT,
    reason="the platform cannot open relative to a directory descriptor",
)
def test_a_directory_replaced_by_a_link_after_the_resolve_is_missing(tmp_path, monkeypatch):
    # The link goes in just before the walk's first open below the working directory, after
    # the check resolved the marker path through the directory it replaces.
    work, outside = _a_cleared_marker_beside_a_present_one(tmp_path)
    assert check_marker(_marker("sub/report.md"), work) == CLEARED
    ran = _swap_once_before_an_open(
        monkeypatch, _link_sub_to(work, outside), lambda path, dir_fd: dir_fd is not None
    )
    assert check_marker(_marker("sub/report.md"), work) == MISSING
    assert ran == ["sub"]


@pytest.mark.skipif(
    not completion_marker_module._OPENS_BY_COMPONENT,
    reason="the platform cannot open relative to a directory descriptor",
)
def test_a_working_directory_replaced_after_it_is_opened_is_never_read(tmp_path, monkeypatch):
    # Another directory put at the working directory's path once the check has opened it, here
    # one holding a present marker at the same relative path, just before the marker path is
    # resolved, is not where the walk starts: the walk reads the directory the check opened. The
    # new directory is given the device and inode of the one it replaces, as a filesystem that
    # reuses an inode may, and is still not read.
    work, _ = _a_cleared_marker_beside_a_present_one(tmp_path)
    root = work.resolve()
    first = os.stat(root)
    real_resolve = Path.resolve
    real_fstat = os.fstat
    ran: list[str] = []

    def resolve_after_the_swap(self, *args, **kwargs):
        if not ran and self.name == "report.md":
            root.rename(root.with_name("work-before"))
            (root / "sub").mkdir(parents=True)
            (root / "sub" / "report.md").write_text(f"{_MARK}\n")
            ran.append(os.fspath(self))
        return real_resolve(self, *args, **kwargs)

    def fstat_with_the_first_identity(fd):
        found = real_fstat(fd)
        if not stat.S_ISDIR(found.st_mode):
            return found
        fields = list(found)
        fields[stat.ST_INO], fields[stat.ST_DEV] = first.st_ino, first.st_dev
        return os.stat_result(fields)

    monkeypatch.setattr(Path, "resolve", resolve_after_the_swap)
    monkeypatch.setattr(os, "fstat", fstat_with_the_first_identity)
    assert check_marker(_marker("sub/report.md"), work) == CLEARED
    assert ran == [os.fspath(root / "sub" / "report.md")]
    # The next check opens the directory now at the path, and reads its marker.
    assert check_marker(_marker("sub/report.md"), work) == PRESENT


def test_without_those_opens_the_check_reads_through_a_replaced_directory(tmp_path, monkeypatch):
    # The bound ADR-0108 Amendment 3 states for a platform that cannot open relative to a
    # directory descriptor: the file outside is read, and only decides whether the run continues.
    work, outside = _a_cleared_marker_beside_a_present_one(tmp_path)
    monkeypatch.setattr(completion_marker_module, "_OPENS_BY_COMPONENT", False)
    target = os.fspath(work.resolve() / "sub" / "report.md")
    ran = _swap_once_before_an_open(
        monkeypatch,
        _link_sub_to(work, outside),
        lambda path, dir_fd: dir_fd is None and os.fspath(path) == target,
    )
    assert check_marker(_marker("sub/report.md"), work) == PRESENT
    assert ran == [target]


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs a named pipe")
def test_a_pipe_at_the_path_is_missing_and_never_waited_on(tmp_path):
    import threading

    fifo = tmp_path / "report.md"
    os.mkfifo(fifo)
    found: list[str] = []

    def run_check() -> None:
        found.append(check_marker(_marker(), tmp_path))

    check = threading.Thread(target=run_check)
    check.start()
    check.join(5)
    try:
        assert not check.is_alive(), "the check waited for a writer on the pipe"
        assert found == [MISSING]
    finally:
        if check.is_alive():
            # Free the waiting open so the thread can end.
            os.close(os.open(fifo, os.O_WRONLY | os.O_NONBLOCK))
            check.join(5)


def test_only_the_first_mebibyte_is_read(tmp_path):
    (tmp_path / "report.md").write_bytes(b"x" * MARKER_READ_BYTES + _MARK.encode())
    assert check_marker(_marker(), tmp_path) == CLEARED
    (tmp_path / "report.md").write_bytes(b"\xff" * 10 + _MARK.encode())
    assert check_marker(_marker(), tmp_path) == PRESENT


def test_the_prompt_names_only_the_settings():
    marker = _marker()
    tail = (
        " Continue the task now. Do not stop to report progress; reply only when "
        f'report.md no longer contains "{_MARK}".'
    )
    assert continuation_prompt(marker, PRESENT) == (
        f'The task is not finished: report.md still contains "{_MARK}".' + tail
    )
    for state in (MISSING, OUTSIDE):
        assert continuation_prompt(marker, state) == (
            "The task is not finished: report.md is missing." + tail
        )


def test_the_reason_names_the_marker_only_when_one_ended_the_run():
    error = CompletionMarkerPresentError(_marker(), MISSING, 1)
    code, summary, _ = resolve_run_reason(status="completed_empty", exception=error)
    assert code == RunReasons.COMPLETED_EMPTY_MARKER_PRESENT == "run.completed_empty.marker_present"
    assert "report.md is missing" in summary
    code, _, _ = resolve_run_reason(status="completed_empty", exception=None)
    assert code == RunReasons.COMPLETED_EMPTY_NO_EVIDENCE


# The run


def _wire(monkeypatch, tmp_path, side_effect, profile: AgentProfile | None = None):
    """The stubbed run of test_agent_resume_on_timeout, with each run directory writing a real
    run.json and teardown's arguments recorded."""
    import lionhub.serve.cli.agent as agent_mod

    calls, instructions, timeouts = _wire_agent_stubs(
        monkeypatch, tmp_path, operate_side_effect=side_effect, profile=profile
    )
    allocate = agent_mod.allocate_run

    def allocate_with_manifest():
        run = allocate()
        path = run.state_root / "run.json"
        run.write_manifest = lambda payload: path.write_text(json.dumps(payload))
        run.read_manifest = lambda: json.loads(path.read_text()) if path.exists() else {}
        return run

    monkeypatch.setattr(agent_mod, "allocate_run", allocate_with_manifest)
    teardown = agent_mod.teardown_agent_persist
    teardowns: list[dict] = []

    async def recording_teardown(ctx, **kwargs):
        teardowns.append(kwargs)
        return await teardown(ctx, **kwargs)

    monkeypatch.setattr(agent_mod, "teardown_agent_persist", recording_teardown)
    errors: list[str] = []
    log_error = agent_mod.log_error

    def recording_log_error(message, *args, **kwargs):
        errors.append(str(message))
        return log_error(message, *args, **kwargs)

    monkeypatch.setattr(agent_mod, "log_error", recording_log_error)
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    return calls, instructions, timeouts, teardowns, errors, work


def _manifest(calls, index=0) -> dict:
    return json.loads((calls["runs"][index].state_root / "run.json").read_text())


@pytest.mark.asyncio
async def test_a_marker_cleared_by_the_first_continuation_completes_the_run(monkeypatch, tmp_path):
    from lionhub.serve.cli.agent import _run_agent

    work_holder: dict[str, Path] = {}

    def side_effect(i):
        if i == 1:
            (work_holder["work"] / "report.md").write_text("STATUS: DONE\n")
        return f"turn {i}"

    calls, instructions, _t, teardowns, _e, work = _wire(monkeypatch, tmp_path, side_effect)
    work_holder["work"] = work
    (work / "report.md").write_text(f"{_MARK}\n")

    result, _p, _b, status, _s = await _run_agent(
        "claude_code/sonnet",
        "write the report",
        cwd=str(work),
        completion_marker=_flags("report.md", _MARK, 3),
    )

    assert calls["n"] == 2
    assert status == "completed"
    assert result == "turn 1"
    assert instructions[1] == continuation_prompt(_marker(count=3), PRESENT)
    record = _manifest(calls)["completion_marker"]
    assert record["file"] == "report.md" and record["max_continuations"] == 3
    assert record["final_state"] == CLEARED
    assert [(c["n"], c["state_before"]) for c in record["continuations"]] == [(1, PRESENT)]
    assert record["continuations"][0]["ended_at"] >= record["continuations"][0]["started_at"]
    assert teardowns[-1]["status"] == "completed"
    assert teardowns[-1]["exception"] is None


@pytest.mark.asyncio
async def test_a_file_never_written_ends_the_run_completed_empty(monkeypatch, tmp_path):
    from lionhub.serve.cli.agent import _run_agent

    calls, instructions, _t, teardowns, errors, work = _wire(
        monkeypatch, tmp_path, lambda i: f"turn {i}"
    )

    _r, _p, _b, status, _s = await _run_agent(
        "claude_code/sonnet",
        "write the report",
        cwd=str(work),
        completion_marker=_flags("report.md", _MARK),
    )

    assert calls["n"] == 2
    assert instructions[1].startswith("The task is not finished: report.md is missing.")
    assert status == "completed_empty"
    record = _manifest(calls)["completion_marker"]
    assert record["final_state"] == MISSING
    assert [c["state_before"] for c in record["continuations"]] == [MISSING]
    assert _manifest(calls)["status"] == "completed_empty"
    sent = teardowns[-1]
    assert sent["status"] == "completed_empty"
    code, _, _ = resolve_run_reason(status=sent["status"], exception=sent["exception"])
    assert code == "run.completed_empty.marker_present"
    assert any(
        "run.completed_empty.marker_present" in line and "final_state missing" in line
        for line in errors
    ), errors


@pytest.mark.asyncio
async def test_a_marker_still_present_after_every_continuation_exits_nonzero(monkeypatch, tmp_path):
    from lionhub.orchestration.job import EXIT_CODE_BY_STATUS
    from lionhub.serve.cli.agent import _run_agent

    calls, _i, _t, _td, _e, work = _wire(monkeypatch, tmp_path, lambda i: f"turn {i}")
    (work / "report.md").write_text(f"{_MARK}\n")

    _r, _p, _b, status, _s = await _run_agent(
        "claude_code/sonnet",
        "write the report",
        cwd=str(work),
        completion_marker=_flags("report.md", _MARK, 2),
    )

    assert calls["n"] == 3
    assert status == "completed_empty"
    assert EXIT_CODE_BY_STATUS[status] == 1
    record = _manifest(calls)["completion_marker"]
    assert [c["n"] for c in record["continuations"]] == [1, 2]
    assert record["final_state"] == PRESENT


@pytest.mark.asyncio
async def test_zero_continuations_checks_without_continuing(monkeypatch, tmp_path):
    from lionhub.serve.cli.agent import _run_agent

    calls, _i, _t, _td, _e, work = _wire(monkeypatch, tmp_path, lambda i: "done")
    (work / "report.md").write_text(f"{_MARK}\n")

    *_, status, _s = await _run_agent(
        "claude_code/sonnet",
        "write",
        cwd=str(work),
        completion_marker=_flags("report.md", _MARK, 0),
    )

    assert calls["n"] == 1
    assert status == "completed_empty"
    assert _manifest(calls)["completion_marker"]["continuations"] == []


@pytest.mark.asyncio
async def test_a_marker_linked_outside_the_directory_ends_outside(monkeypatch, tmp_path):
    from lionhub.serve.cli.agent import _run_agent

    calls, _i, _t, teardowns, _e, work = _wire(monkeypatch, tmp_path, lambda i: "done")
    (tmp_path / "elsewhere.md").write_text("STATUS: DONE\n")
    (work / "report.md").symlink_to(tmp_path / "elsewhere.md")

    *_, status, _s = await _run_agent(
        "claude_code/sonnet",
        "write",
        cwd=str(work),
        completion_marker=_flags("report.md", _MARK, 1),
    )

    assert calls["n"] == 2
    assert status == "completed_empty"
    record = _manifest(calls)["completion_marker"]
    assert record["final_state"] == OUTSIDE
    assert [c["state_before"] for c in record["continuations"]] == [OUTSIDE]
    code, _, _ = resolve_run_reason(
        status=teardowns[-1]["status"], exception=teardowns[-1]["exception"]
    )
    assert code == "run.completed_empty.marker_present"


@pytest.mark.asyncio
async def test_a_spent_deadline_ends_the_run_timed_out_before_a_continuation(monkeypatch, tmp_path):
    from lionhub.serve.cli.agent import _run_agent

    def side_effect(i):
        time.sleep(1.2)
        return "slow"

    calls, _i, _t, _td, _e, work = _wire(monkeypatch, tmp_path, side_effect)
    (work / "report.md").write_text(f"{_MARK}\n")

    *_, status, _s = await _run_agent(
        "claude_code/sonnet",
        "write",
        cwd=str(work),
        timeout=1,
        completion_marker=_flags("report.md", _MARK, 3),
    )

    assert calls["n"] == 1
    assert status == "timed_out"
    record = _manifest(calls)["completion_marker"]
    # Entered before its turn started, so the continuation that never ran is on record with no end.
    assert [(c["n"], c["ended_at"]) for c in record["continuations"]] == [(1, None)]
    assert record["final_state"] is None


@pytest.mark.asyncio
async def test_a_continuation_shares_the_runs_deadline(monkeypatch, tmp_path):
    from lionhub.serve.cli.agent import _run_agent

    calls, _i, timeouts, _td, _e, work = _wire(monkeypatch, tmp_path, lambda i: "turn")
    (work / "report.md").write_text(f"{_MARK}\n")

    await _run_agent(
        "claude_code/sonnet",
        "write",
        cwd=str(work),
        timeout=30,
        completion_marker=_flags("report.md", _MARK, 2),
    )

    assert calls["n"] == 3
    assert all(t is not None and 0 < t <= 30 for t in timeouts), timeouts
    assert timeouts == sorted(timeouts, reverse=True)


@pytest.mark.asyncio
async def test_a_steer_queued_at_a_turn_end_runs_before_the_next_continuation(
    monkeypatch, tmp_path
):
    import lionhub.serve.cli.agent as agent_mod
    from lionhub.serve.cli.agent import _run_agent

    order: list[str] = []

    def side_effect(i):
        order.append(f"turn {i}")
        return f"turn {i}"

    calls, instructions, _t, _td, _e, work = _wire(monkeypatch, tmp_path, side_effect)
    (work / "report.md").write_text(f"{_MARK}\n")
    drains = {"n": 0}

    async def fake_drain(live, branch, **kwargs):
        drains["n"] += 1
        order.append(f"drain {drains['n']}")
        if drains["n"] == 2:
            # A steer queued during the first continuation: it runs, and its turn clears the
            # marker, so the check after it starts no second continuation.
            (work / "report.md").write_text("STATUS: DONE\n")
            order.append("steer")
            return "steered"
        return None

    monkeypatch.setattr(agent_mod, "_drain_pending_steers", fake_drain)

    result, *_, status, _s = await _run_agent(
        "claude_code/sonnet",
        "write",
        cwd=str(work),
        completion_marker=_flags("report.md", _MARK, 3),
    )

    assert order == ["turn 0", "drain 1", "turn 1", "drain 2", "steer"]
    assert status == "completed"
    assert result == "steered"
    assert len(_manifest(calls)["completion_marker"]["continuations"]) == 1


@pytest.mark.asyncio
async def test_a_resume_after_a_timeout_carries_the_continuations_left(monkeypatch, tmp_path):
    import lionhub.serve.cli.agent as agent_mod

    work_holder: dict[str, Path] = {}

    def side_effect(i):
        if i == 1:
            raise TimeoutError("the continuation ran out of time")
        if i == 3:
            (work_holder["work"] / "report.md").write_text("STATUS: DONE\n")
        return f"turn {i}"

    calls, instructions, _t, _td, _e, work = _wire(monkeypatch, tmp_path, side_effect)
    work_holder["work"] = work
    (work / "report.md").write_text(f"{_MARK}\n")
    run_agent = agent_mod._run_agent
    markers: list = []

    async def recording_run_agent(*args, **kwargs):
        markers.append(kwargs.get("completion_marker"))
        return await run_agent(*args, **kwargs)

    monkeypatch.setattr(agent_mod, "_run_agent", recording_run_agent)

    *_, status, _s = await recording_run_agent(
        "claude_code/sonnet",
        "write",
        cwd=str(work),
        timeout=60,
        resume_on_timeout=True,
        completion_marker=_flags("report.md", _MARK, 3),
    )

    assert calls["n"] == 4
    assert status == "completed"
    assert instructions[2].endswith("continue and conclude the task")
    assert markers[1] == {"file": "report.md", "text": _MARK, "max_continuations": 2}
    first, resumed = _manifest(calls, 0), _manifest(calls, 1)
    assert [c["ended_at"] for c in first["completion_marker"]["continuations"]] == [None]
    # The first attempt timed out before a check decided it.
    assert first["completion_marker"]["final_state"] is None
    assert resumed["completion_marker"]["max_continuations"] == 2
    assert resumed["completion_marker"]["final_state"] == CLEARED
    assert len(resumed["completion_marker"]["continuations"]) == 1


@pytest.mark.asyncio
async def test_settings_that_cannot_run_are_refused_before_a_run_exists(monkeypatch, tmp_path):
    from lionhub.serve.cli.agent import _run_agent

    calls, *_ = _wire(monkeypatch, tmp_path, lambda i: "never")

    with pytest.raises(ConfigurationError, match="no file is named"):
        await _run_agent("claude_code/sonnet", "write", completion_marker=_flags(count=2))

    assert calls["n"] == 0
    assert calls["runs"] == []


@pytest.mark.asyncio
async def test_the_profile_supplies_the_marker(monkeypatch, tmp_path):
    from lionhub.serve.cli.agent import _run_agent

    profile = _parse_profile(
        "role",
        "---\nmodel: claude_code/sonnet\ncompletion_marker:\n  file: report.md\n"
        f"  text: '{_MARK}'\n---\nWork.\n",
    )
    calls, _i, _t, _td, _e, work = _wire(monkeypatch, tmp_path, lambda i: "done", profile)
    (work / "report.md").write_text(f"{_MARK}\n")

    *_, status, _s = await _run_agent(None, "write", agent_name="role", cwd=str(work))

    assert calls["n"] == 2
    assert status == "completed_empty"


# The command line


def _agent_parser() -> argparse.ArgumentParser:
    from lionhub.serve.cli.agent import add_agent_subparser

    root = argparse.ArgumentParser(prog="li", add_help=False)
    add_agent_subparser(root.add_subparsers(dest="command"))
    return root


def test_the_agent_command_takes_the_three_flags():
    ns = _agent_parser().parse_args(
        [
            "agent",
            "--completion-file",
            "report.md",
            "--completion-marker",
            _MARK,
            "--max-continuations",
            "5",
            "claude_code/sonnet",
            "write",
        ]
    )
    assert (ns.completion_file, ns.completion_marker, ns.max_continuations) == (
        "report.md",
        _MARK,
        5,
    )


@pytest.mark.parametrize("count", ["6", "-1"])
def test_the_agent_command_refuses_a_count_outside_zero_to_five(count):
    with pytest.raises(SystemExit):
        _agent_parser().parse_args(["agent", "--max-continuations", count, "write"])


@pytest.mark.parametrize("surface", [["o", "flow"], ["o", "fanout"]])
@pytest.mark.parametrize(
    "flag",
    [
        ["--completion-file", "report.md"],
        ["--completion-marker", _MARK],
        ["--max-continuations", "1"],
    ],
)
def test_flow_and_fanout_do_not_take_the_flags(surface, flag):
    from lionhub.serve.cli.orchestrate import add_orchestrate_subparser

    root = argparse.ArgumentParser(prog="li", add_help=False)
    add_orchestrate_subparser(root.add_subparsers(dest="command"))
    with pytest.raises(SystemExit):
        root.parse_args([*surface, *flag, "probe prompt"])


# The command line of every turn

_PAIRED = {"--sandbox", "-s", "--disable", "--enable", "--add-dir", "-C", "--cd", "-p", "--profile"}


def _containment(argv: list[str]) -> list[str]:
    """The flags of a codex command line that decide what the child may reach."""
    kept: list[str] = []
    i = 0
    while i < len(argv):
        token = argv[i]
        if token == "--ignore-user-config":
            kept.append(token)
        elif token in _PAIRED and i + 1 < len(argv):
            value = argv[i + 1]
            if token in ("-p", "--profile") and value.startswith("lionagi-mcp-"):
                value = "lionagi-mcp-*"
            kept.append(f"{token} {value}")
            i += 1
        elif token == "-c" and i + 1 < len(argv):
            setting = argv[i + 1]
            if setting.startswith(("mcp_servers.", "sandbox", "features.")):
                kept.append(f"-c {setting}")
            i += 1
        i += 1
    return sorted(kept)


def _record_codex_spawns(monkeypatch, tmp_path, work: Path, *, clear_on: int | None):
    """Stand in for the codex child: record each command line, answer like codex does, and
    clear the marker on the invocation numbered *clear_on*."""
    from lionhub.providers.openai import _codex_project_layers as project_layers
    from lionhub.providers.openai import codex as codex_mod

    spawned: list[list[str]] = []

    async def stand_in(cmd, **kwargs):
        prepare = kwargs.get("_prepare_argv")
        argv = prepare(dict(kwargs.get("env") or os.environ)) if prepare is not None else cmd
        spawned.append(list(argv))
        if clear_on is not None and len(spawned) == clear_on:
            (work / "report.md").write_text("STATUS: DONE\n")
        yield {"type": "thread.started", "thread_id": "0199a6f2-0000-7000-8000-000000000001"}
        yield {
            "type": "item.completed",
            "item": {"id": f"item_{len(spawned)}", "type": "agent_message", "text": "progress"},
        }
        yield {
            "type": "turn.completed",
            "usage": {"input_tokens": 10, "cached_input_tokens": 0, "output_tokens": 5},
        }

    system_config = tmp_path / "system-config.toml"
    monkeypatch.setattr(project_layers, "_SYSTEM_CONFIG", system_config)
    monkeypatch.setattr(codex_mod, "CODEX_CLI", "codex")
    monkeypatch.setattr(codex_mod, "_linked_worktree_git_writable_roots", lambda _cwd: ())
    monkeypatch.setattr(codex_mod, "ndjson_from_cli", stand_in)
    return spawned


def _wire_codex_run(monkeypatch, tmp_path, profile: AgentProfile | None = None):
    """A real Branch.operate on a codex chat model; only the child process is stood in for."""
    import lionhub.serve.cli.agent as agent_mod
    from lionagi.service.manager import iModelManager

    from . import _agent_run_stubs as run_stubs
    from .test_agent_resume_on_timeout import _wire_owned_persistence, _wire_run_directories

    run_stubs.patch_model_defaults(monkeypatch, agent_mod, iModelManager)
    _wire_owned_persistence(monkeypatch, agent_mod, session_id="sess-marker")
    run_stubs.patch_run_metadata(monkeypatch, agent_mod)
    runs = _wire_run_directories(monkeypatch, agent_mod, tmp_path)
    if profile is not None:
        monkeypatch.setattr(agent_mod, "load_agent_profile", lambda name: profile)
    launch = tmp_path / "launch"
    launch.mkdir(exist_ok=True)
    monkeypatch.chdir(launch)
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    return runs, work


@pytest.mark.asyncio
async def test_every_turn_of_a_codex_run_has_the_first_turns_containment(
    monkeypatch, tmp_path, codex_home
):
    from lionhub.serve.cli.agent import _run_agent

    codex_home.write_config({"ambient": {"command": "ambient-server"}})
    _runs, work = _wire_codex_run(monkeypatch, tmp_path)
    (work / "report.md").write_text(f"{_MARK}\n")
    spawned = _record_codex_spawns(monkeypatch, tmp_path, work, clear_on=3)

    *_, status, _s = await _run_agent(
        "codex/gpt-5.5",
        "write the report",
        cwd=str(work),
        workload="light",
        no_mcp_config=True,
        completion_marker=_flags("report.md", _MARK, 3),
    )

    assert status == "completed"
    assert len(spawned) == 3
    assert "--ignore-user-config" in _containment(spawned[0]), spawned[0]
    # The whole command line, not the containment projection: a flag the projection does not
    # list could change on a continuation and leave the projections equal.
    assert spawned[1:] == [spawned[0]] * 2, spawned


@pytest.mark.asyncio
async def test_the_projection_moves_with_the_workload(monkeypatch, tmp_path, codex_home):
    from lionhub.serve.cli.agent import _run_agent

    # The control for the test above: another workload gives another projection, so its
    # equality compares something a dropped workload would change.
    codex_home.write_config({})
    projections = {}
    for workload in ("light", "heavy"):
        root = tmp_path / workload
        root.mkdir()
        _runs, work = _wire_codex_run(monkeypatch, root)
        spawned = _record_codex_spawns(monkeypatch, root, work, clear_on=None)
        await _run_agent("codex/gpt-5.5", "write", cwd=str(work), workload=workload)
        projections[workload] = _containment(spawned[0])

    assert projections["light"] != projections["heavy"], projections


# The notice


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("manifest", "expected"),
    [
        ({"completion_marker": {"final_state": PRESENT}}, PRESENT),
        ({"completion_marker": {"final_state": CLEARED}}, CLEARED),
        ({"completion_marker": {"final_state": None}}, None),
        ({}, None),
    ],
    ids=["present", "cleared", "undecided", "no-marker"],
)
async def test_the_notice_names_the_marker_state_only_once_a_check_decided_it(
    monkeypatch, tmp_path, manifest, expected
):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from lionhub.orchestration.runs import RunDir
    from lionhub.serve.cli.orchestrate._notify import deliver_flow_notify_now
    from lionhub.state.lifecycle import notify_settings

    run = RunDir(
        run_id="marker-notice",
        state_root=tmp_path / "state",
        artifact_root=tmp_path / "artifacts",
    )
    run.ensure_state_dirs()
    run.write_manifest({"status": "completed", **manifest})
    payloads: list[dict] = []

    async def spawn(argv, env, _marker):
        payloads.append(json.loads(env["LIONAGI_NOTIFY_PAYLOAD"]))
        return SimpleNamespace(communicate=AsyncMock(return_value=(b"", b"")), returncode=0), None

    monkeypatch.setattr(notify_settings, "_spawn_in_group", spawn)
    await deliver_flow_notify_now(
        override="capture-notify",
        run=run,
        entity_kind="invocation",
        entity_id="inv-marker",
        invocation_id="inv-marker",
        flow_kind="agent",
        playbook=None,
        save_dir=str(run.artifact_root),
        cwd=str(tmp_path),
        started_at=1.0,
        final_response="done",
        terminal_status="completed",
        reason_code=RunReasons.COMPLETED_OK,
        occurred_at=2.0,
    )

    [payload] = payloads
    assert ("completion_marker_state" in payload) is (expected is not None)
    assert payload.get("completion_marker_state") == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("report", "expected"),
    [(None, MISSING), ("STATUS: DONE\n", CLEARED)],
    ids=["never-written", "cleared"],
)
async def test_the_notice_reads_the_state_the_run_wrote(monkeypatch, tmp_path, report, expected):
    # The run writes its marker record into run.json and the notice reads it back from
    # there: a key spelt differently on either side drops the state from every notice.
    from lionhub.serve.cli.agent import _run_agent
    from lionhub.serve.cli.orchestrate._notify import _completion_marker_state

    calls, _i, _t, _d, _e, work = _wire(monkeypatch, tmp_path, lambda i: f"turn {i}")
    if report is not None:
        (work / "report.md").write_text(report)

    await _run_agent(
        "claude_code/sonnet",
        "write the report",
        cwd=str(work),
        completion_marker=_flags("report.md", _MARK),
    )

    assert _completion_marker_state(calls["runs"][0]) == expected


# Flows and fan-outs do not check a marker, and say so

_MARKER_PROFILE = {"file": "report.md", "text": _MARK}


def _unused(name: str, command: str) -> str:
    return (
        f"agent profile {name!r} sets completion_marker, which has no effect on "
        f"`li {command}`; only `li agent` checks it."
    )


@pytest.fixture
def orchestration_warnings(monkeypatch):
    import lionhub.serve.cli.orchestrate._orchestration as orch

    seen: list[str] = []
    monkeypatch.setattr(orch, "warn", seen.append)
    return seen


def _serve_profiles(monkeypatch, profiles: dict[str, AgentProfile]) -> None:
    import lionhub.serve.cli.orchestrate._orchestration as orch

    def load(name, *args, **kwargs):
        try:
            return profiles[name]
        except KeyError:
            raise FileNotFoundError(name) from None

    monkeypatch.setattr(orch, "load_agent_profile", load)
    monkeypatch.setattr(orch, "role_config", lambda role, pack=None: None)


def _worker_env(command: str | None):
    from types import SimpleNamespace

    import lionhub.serve.cli.orchestrate._orchestration as orch

    return orch.OrchestrationEnv(
        run=SimpleNamespace(),
        session=SimpleNamespace(),
        orc_branch=SimpleNamespace(),
        builder=SimpleNamespace(),
        orc_profile=None,
        orc_profile_name=None,
        default_model_spec="codex/gpt-5.5",
        bare=False,
        effort=None,
        theme=None,
        yolo=False,
        bypass=False,
        verbose=False,
        fast=False,
        cwd=None,
        command=command,
    )


def test_a_worker_profile_with_a_marker_is_named_once_per_run(monkeypatch, orchestration_warnings):
    import lionhub.serve.cli.orchestrate._orchestration as orch

    marked = AgentProfile(name="writer", model="codex/gpt-5.5", completion_marker=_MARKER_PROFILE)
    _serve_profiles(monkeypatch, {"writer": marked, "plain": AgentProfile(name="plain")})
    env = _worker_env("orchestrate flow")

    for role in ("writer", "plain", "writer", "writer"):
        orch._resolve_worker_model_spec(env, role)

    assert orchestration_warnings == [_unused("writer", "orchestrate flow")]
    assert env.reported_completion_markers == {"writer"}

    # A second run is told again.
    orch._resolve_worker_model_spec(_worker_env("play"), "writer")
    assert orchestration_warnings == [
        _unused("writer", "orchestrate flow"),
        _unused("writer", "play"),
    ]


def test_a_run_that_names_no_command_names_the_three_kinds(monkeypatch, orchestration_warnings):
    import lionhub.serve.cli.orchestrate._orchestration as orch

    marked = AgentProfile(name="writer", model="codex/gpt-5.5", completion_marker=_MARKER_PROFILE)
    _serve_profiles(monkeypatch, {"writer": marked})

    orch._resolve_worker_model_spec(_worker_env(None), "writer")

    assert orchestration_warnings == [
        "agent profile 'writer' sets completion_marker, which has no effect on "
        "a flow, fan-out or play; only `li agent` checks it."
    ]


def test_each_worker_profile_with_a_marker_is_named(monkeypatch, orchestration_warnings):
    import lionhub.serve.cli.orchestrate._orchestration as orch

    _serve_profiles(
        monkeypatch,
        {
            name: AgentProfile(name=name, completion_marker=_MARKER_PROFILE)
            for name in ("writer", "critic")
        },
    )
    env = _worker_env("orchestrate fanout")

    for role in ("writer", "critic", "critic"):
        orch._resolve_worker_model_spec(env, role)

    assert orchestration_warnings == [
        _unused("writer", "orchestrate fanout"),
        _unused("critic", "orchestrate fanout"),
    ]


# completion_status is checked by `li agent` alone too, and is named the same way


def _unused_status(name: str, command: str) -> str:
    return (
        f"agent profile {name!r} sets completion_status, which has no effect on "
        f"`li {command}`; only `li agent` checks it."
    )


def test_a_worker_profile_with_completion_status_is_named_once_per_run(
    monkeypatch, orchestration_warnings
):
    import lionhub.serve.cli.orchestrate._orchestration as orch

    _serve_profiles(
        monkeypatch,
        {
            "writer": AgentProfile(name="writer", model="codex/gpt-5.5", completion_status=True),
            "critic": AgentProfile(
                name="critic",
                model="codex/gpt-5.5",
                completion_marker=_MARKER_PROFILE,
                completion_status=True,
            ),
            "plain": AgentProfile(name="plain"),
        },
    )
    env = _worker_env("orchestrate flow")

    for role in ("writer", "plain", "critic", "writer", "critic"):
        orch._resolve_worker_model_spec(env, role)

    # Each key a profile sets is named once, and a profile setting both is told of both.
    assert orchestration_warnings == [
        _unused_status("writer", "orchestrate flow"),
        _unused("critic", "orchestrate flow"),
        _unused_status("critic", "orchestrate flow"),
    ]
    assert env.reported_completion_status == {"writer", "critic"}
    assert env.reported_completion_markers == {"critic"}

    # A second run is told again.
    orch._resolve_worker_model_spec(_worker_env("play"), "writer")
    assert orchestration_warnings[-1] == _unused_status("writer", "play")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("pattern", "command"),
    [("Flow", "orchestrate flow"), ("Fanout", "orchestrate fanout"), ("Flow", "play")],
)
async def test_an_orchestrator_profile_with_completion_status_is_named_before_its_run(
    monkeypatch, tmp_path, orchestration_warnings, pattern, command
):
    import lionhub.serve.cli.orchestrate._orchestration as orch

    class _Allocated(Exception):
        pass

    def allocate(*args, **kwargs):
        raise _Allocated

    status = AgentProfile(name="orc", model="codex/gpt-5.5", completion_status=True)
    _serve_profiles(monkeypatch, {"orc": status})
    monkeypatch.setattr(orch, "allocate_run", allocate)

    with pytest.raises(_Allocated):
        await orch.setup_orchestration(
            pattern_name=pattern,
            model_spec=None,
            agent_name="orc",
            save_dir=tmp_path / "runs",
            cwd=str(tmp_path),
            yolo=False,
            verbose=False,
            effort=None,
            theme=None,
            no_mcp_config=True,
            command=command,
        )

    told = [w for w in orchestration_warnings if "completion_" in w]
    assert told == [_unused_status("orc", command)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("pattern", "command"),
    [("Flow", "orchestrate flow"), ("Fanout", "orchestrate fanout"), ("Flow", "play")],
)
async def test_an_orchestrator_profile_with_a_marker_is_named_before_its_run(
    monkeypatch, tmp_path, orchestration_warnings, pattern, command
):
    import lionhub.serve.cli.orchestrate._orchestration as orch

    class _Allocated(Exception):
        pass

    def allocate(*args, **kwargs):
        raise _Allocated

    marked = AgentProfile(name="orc", model="codex/gpt-5.5", completion_marker=_MARKER_PROFILE)
    _serve_profiles(monkeypatch, {"orc": marked})
    monkeypatch.setattr(orch, "allocate_run", allocate)

    with pytest.raises(_Allocated):
        await orch.setup_orchestration(
            pattern_name=pattern,
            model_spec=None,
            agent_name="orc",
            save_dir=tmp_path / "runs",
            cwd=str(tmp_path),
            yolo=False,
            verbose=False,
            effort=None,
            theme=None,
            no_mcp_config=True,
            command=command,
        )

    told = [w for w in orchestration_warnings if "completion_marker" in w]
    assert told == [_unused("orc", command)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("module", "runner", "kwargs", "command"),
    [
        ("flow", "_run_flow", {}, "orchestrate flow"),
        ("flow", "_run_flow", {"playbook_name": "review"}, "play"),
        ("fanout", "_run_fanout", {}, "orchestrate fanout"),
        ("fanout", "_run_fanout", {"playbook_name": "review"}, "play"),
    ],
)
async def test_each_command_tells_its_run_which_command_it_is(
    monkeypatch, module, runner, kwargs, command
):
    import importlib

    mod = importlib.import_module(f"lionhub.serve.cli.orchestrate.{module}")

    class _SetUp(Exception):
        pass

    seen: dict = {}

    async def setup(**setup_kwargs):
        seen.update(setup_kwargs)
        raise _SetUp

    monkeypatch.setattr(mod, "setup_orchestration", setup)
    monkeypatch.setattr(mod, "stamp_worker_depth", lambda: None)

    with pytest.raises(_SetUp):
        await getattr(mod, runner)("codex/gpt-5.5", "task", **kwargs)

    assert seen["command"] == command
