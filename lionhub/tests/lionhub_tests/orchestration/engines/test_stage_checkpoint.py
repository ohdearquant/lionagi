# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Stage checkpoints for the review and coding engines (ADR-0034 Amendment 5)."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
from pydantic import BaseModel

from lionhub.orchestration.engines import checkpoint as checkpoint_module
from lionhub.orchestration.engines import coding as coding_module
from lionhub.orchestration.engines import engine as engine_module
from lionhub.orchestration.engines.checkpoint import (
    CHECKPOINT_VERSION,
    CheckpointError,
    StageCheckpoint,
    check_inputs,
    input_digest,
    path_digest,
    record_unit,
    workspace_moves,
)
from lionhub.orchestration.engines.coding import (
    ChangeProposed,
    CodingEngine,
    WorkPlanned,
    _porcelain_entries,
    _porcelain_paths,
    _repo_path,
)
from lionhub.orchestration.engines.coding import VerifyResult as CodeVerifyResult
from lionhub.orchestration.engines.review import (
    DimensionClean,
    IssueFound,
    ReviewEngine,
    VerifyResult,
    _clean_ref,
    _verify_key,
    _verify_ref,
)

# -- the file -----------------------------------------------------------------


class _Ev(BaseModel):
    text: str


def _store(path, *, engine="test", digest="d1") -> StageCheckpoint:
    return StageCheckpoint(path, engine=engine, digest=digest, event_types=(_Ev,))


def _doc(**over):
    doc = {"version": CHECKPOINT_VERSION, "engine": "test", "input_digest": "d1", "units": []}
    doc.update(over)
    return doc


def test_a_new_checkpoint_is_written_empty_and_round_trips(tmp_path):
    path = tmp_path / "ckpt.json"
    store = _store(path).open()
    try:
        assert json.loads(path.read_text()) == _doc()
        store.record("a", [_Ev(text="one")], state={"head": None, "paths": {}})
        store.record("b", [_Ev(text="two"), _Ev(text="three")])
        store.record("a", [_Ev(text="again")])
    finally:
        store.close()

    again = _store(path).open()
    try:
        assert again.units() == ["b", "a"]
        assert [e.text for e in again.events("b")] == ["two", "three"]
        assert [e.text for e in again.events("a")] == ["again"]
        assert again.state("a") is None
        again.discard(["b", "missing"])
    finally:
        again.close()
    assert [u["unit"] for u in json.loads(path.read_text())["units"]] == ["a"]


def test_a_second_run_is_refused_while_the_first_holds_the_checkpoint(tmp_path):
    path = tmp_path / "ckpt.json"
    first = _store(path).open()
    try:
        with pytest.raises(CheckpointError, match="is held by another run"):
            _store(path).open()
    finally:
        first.close()
    _store(path).open().close()


def test_a_closed_checkpoint_writes_nothing(tmp_path):
    path = tmp_path / "ckpt.json"
    store = _store(path).open()
    store.close()
    store.close()
    store.record("late", [_Ev(text="x")])
    assert json.loads(path.read_text())["units"] == []


def test_remove_deletes_the_file_and_forgets_its_units(tmp_path):
    path = tmp_path / "ckpt.json"
    store = _store(path).open()
    try:
        store.record("a", [_Ev(text="one")])
        store.remove()
        assert not path.exists()
        assert store.units() == []
    finally:
        store.close()

    # A store that no longer holds the lock removes nothing.
    path.write_text("kept")
    store.remove()
    assert path.read_text() == "kept"


@pytest.mark.parametrize(
    ("content", "reason"),
    [
        (b"{not json", "is not readable JSON"),
        (json.dumps([]).encode(), "is not a stage checkpoint"),
        (json.dumps(_doc(version=CHECKPOINT_VERSION + 1)).encode(), "has version"),
        (json.dumps(_doc(engine="other")).encode(), "written by the 'other' engine"),
        (json.dumps(_doc(input_digest="d2")).encode(), "different input"),
        (
            json.dumps(
                _doc(units=[{"unit": "a", "events": [{"type": "Nope", "data": {}}]}])
            ).encode(),
            "names event type 'Nope'",
        ),
        (
            json.dumps(
                _doc(units=[{"unit": "a", "events": [{"type": "_Ev", "data": {}}]}])
            ).encode(),
            "holds a _Ev event that does not validate",
        ),
        (
            json.dumps(
                _doc(units=[{"unit": "a", "events": []}, {"unit": "a", "events": []}])
            ).encode(),
            "is not a stage checkpoint",
        ),
    ],
)
def test_a_checkpoint_this_run_cannot_use_is_refused(tmp_path, content, reason):
    path = tmp_path / "ckpt.json"
    path.write_bytes(content)
    with pytest.raises(CheckpointError, match=reason):
        _store(path).open()
    # The refusal released the lock and left the file as it was.
    assert path.read_bytes() == content
    path.write_bytes(json.dumps(_doc()).encode())
    _store(path).open().close()


def test_a_failed_write_is_reported_and_the_run_goes_on(tmp_path):
    path = tmp_path / "ckpt.json"
    store = _store(path).open()
    notes: list = []

    class _Run:
        _checkpoint = store

        def notify(self, kind, **data):
            notes.append((kind, data))

    def refuse():
        raise CheckpointError("checkpoint x cannot be written: disk full")

    store._write = refuse
    try:
        assert record_unit(_Run(), "a", [_Ev(text="x")]) is False
    finally:
        store.close()
    assert notes == [
        (
            "checkpoint_write_failed",
            {"unit": "a", "error": "checkpoint x cannot be written: disk full"},
        )
    ]
    assert json.loads(path.read_text())["units"] == []


def test_input_digest_ignores_key_order_and_sees_values():
    assert input_digest({"a": 1, "b": [1, 2]}) == input_digest({"b": [1, 2], "a": 1})
    assert input_digest({"a": 1}) != input_digest({"a": 2})


def test_path_digest_names_each_kind_of_path(tmp_path):
    f = tmp_path / "f"
    f.write_bytes(b"abc")
    assert path_digest(tmp_path / "missing") == "absent"
    assert path_digest(tmp_path) == "dir"
    assert path_digest(f).startswith("sha256:")
    before = path_digest(f)
    f.write_bytes(b"abd")
    assert path_digest(f) != before
    link = tmp_path / "link"
    link.symlink_to("f")
    first = path_digest(link)
    assert first.startswith("link:")
    link.unlink()
    link.symlink_to("elsewhere")
    assert path_digest(link) != first


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="no named pipes here")
def test_path_digest_does_not_read_a_pipe(tmp_path):
    pipe = tmp_path / "pipe"
    os.mkfifo(pipe)
    assert path_digest(pipe).startswith("special:")


def test_workspace_moves_names_each_path_that_differs():
    recorded = {
        "paths": {
            "same": "sha256:1",
            "edited": "sha256:1",
            "gone": "sha256:1",
            "absent": "absent",
            "unread": "unreadable",
        }
    }
    current = {
        "paths": {
            "same": "sha256:1",
            "edited": "sha256:2",
            "gone": "absent",
            "absent": "sha256:3",
            "unread": "unreadable",
            "new": "sha256:4",
        },
        "listed": ["same", "new"],
    }
    assert workspace_moves(recorded, current) == ["absent", "edited", "gone", "new", "unread"]
    assert workspace_moves(recorded, {"paths": dict(recorded["paths"], unread="x")}) == ["unread"]


def test_porcelain_paths_reads_both_sides_of_a_rename():
    listing = b"?? a b.py\0R  new.py\0old.py\0 M c.py\0"
    assert _porcelain_paths(listing) == ["a b.py", "new.py", "old.py", "c.py"]
    assert _porcelain_paths(b"") == []
    assert _porcelain_paths(b"?? nested/\0") == ["nested"]


def test_porcelain_entries_give_the_original_path_of_a_rename_no_status():
    # The original path here is a file named "?? old.py": it must not read as untracked.
    listing = b"R  new.py\0?? old.py\0?? c.py\0"
    assert _porcelain_entries(listing) == [(b"R ", "new.py"), (b"", "?? old.py"), (b"??", "c.py")]


def test_repo_path_keeps_paths_inside_the_repository(tmp_path):
    top = tmp_path / "repo"
    (top / "pkg").mkdir(parents=True)
    assert _repo_path(top, "a.py", str(top / "pkg")) == "pkg/a.py"
    assert _repo_path(top, str(top / "b.py"), "/") == "b.py"
    assert _repo_path(top, "../outside.py", str(top)) is None
    assert _repo_path(top, str(top), "/") is None


# -- review -------------------------------------------------------------------


class _Emitter:
    def __init__(self, run, name, event):
        self.name = name
        self._run = run
        self._event = event

    async def operate(self, *, instruction):
        if self._event is not None:
            event, self._event = self._event, None
            await self._run.emit(event)


def _review_make(run, events_by_name, made):
    async def fake_make(role, *, name=None, **kw):
        made.append(name)
        if name == "verdict":

            class _Synth:
                async def operate(self, *, instruction):
                    return "APPROVE"

            return _Synth()
        return _Emitter(run, name, events_by_name.get(name))

    return fake_make


def _reused(events):
    return [e for e in events if e.get("type") == "stage_reused"]


_ISSUE = IssueFound(dimension="security", description="sqli", severity="critical")


def _review_events(dims):
    return {
        "review-correctness": DimensionClean(dimension="correctness", rationale="checked"),
        "review-security": _ISSUE.model_copy(),
        "verify-security": VerifyResult(issue="sqli", ref=_verify_ref(_ISSUE), holds=True),
        "verify-clean": VerifyResult(issue="CLEAN", ref=_clean_ref(dims), holds=True),
    }


async def _review(path, dims, events, made, notes=None):
    eng = ReviewEngine(dimensions=dims)
    run = eng.new_run(on_event=(notes.append if notes is not None else None))
    run.make_agent = _review_make(run, events, made)
    await eng._run(run, "ARTIFACT", checkpoint=str(path))
    return run


@pytest.mark.asyncio
async def test_review_resume_reuses_dimensions_and_their_verification(tmp_path):
    dims = ("correctness", "security")
    path = tmp_path / "ckpt.json"
    made: list = []
    await _review(path, dims, _review_events(dims), made)
    assert {"review-correctness", "review-security", "verify-security"} <= set(made)
    units = [u["unit"] for u in json.loads(path.read_text())["units"]]
    assert set(units) == {"review:correctness", "review:security", _verify_key(_ISSUE)}

    made2: list = []
    notes: list = []
    run = await _review(path, dims, {}, made2, notes)
    assert made2 == ["verdict"]
    assert [i.description for i in run.by_type(IssueFound)] == ["sqli"]
    assert [v.ref for v in run.by_type(VerifyResult)] == [_verify_ref(_ISSUE)]
    assert sorted(n["stage"] for n in _reused(notes)) == ["review", "review", "verify"]


@pytest.mark.asyncio
async def test_review_resume_verifies_again_an_issue_whose_verification_was_not_saved(tmp_path):
    dims = ("correctness", "security")
    path = tmp_path / "ckpt.json"
    await _review(path, dims, _review_events(dims), [])
    doc = json.loads(path.read_text())
    doc["units"] = [u for u in doc["units"] if u["unit"] != _verify_key(_ISSUE)]
    path.write_text(json.dumps(doc))

    made: list = []
    run = await _review(path, dims, _review_events(dims), made)
    assert "review-security" not in made and "review-correctness" not in made
    assert "verify-security" in made
    assert len(run.by_type(VerifyResult)) == 1


@pytest.mark.asyncio
async def test_review_resume_reuses_the_clean_audit_only_with_every_dimension(tmp_path):
    dims = ("correctness", "style")
    events = {
        "review-correctness": DimensionClean(dimension="correctness", rationale="checked"),
        "review-style": DimensionClean(dimension="style", rationale="checked"),
        "verify-clean": VerifyResult(issue="CLEAN", ref=_clean_ref(dims), holds=True),
    }
    path = tmp_path / "ckpt.json"
    await _review(path, dims, dict(events), [])
    whole = json.loads(path.read_text())
    assert {u["unit"] for u in whole["units"]} == {
        "review:correctness",
        "review:style",
        "verify_clean",
    }

    made: list = []
    await _review(path, dims, {}, made)
    assert made == ["verdict"]

    whole["units"] = [u for u in whole["units"] if u["unit"] != "review:style"]
    path.write_text(json.dumps(whole))
    made = []
    run = await _review(path, dims, dict(events), made)
    assert "review-correctness" not in made
    assert "review-style" in made and "verify-clean" in made
    assert len([v for v in run.by_type(VerifyResult) if v.ref == _clean_ref(dims)]) == 1


@pytest.mark.asyncio
async def test_review_refuses_a_checkpoint_for_other_dimensions(tmp_path):
    path = tmp_path / "ckpt.json"
    await _review(path, ("correctness",), {}, [])
    made: list = []
    with pytest.raises(CheckpointError, match="different input"):
        await _review(path, ("correctness", "security"), {}, made)
    assert made == []


# -- coding -------------------------------------------------------------------

_FAIL = [sys.executable, "-c", "raise SystemExit(1)"]
_PASS = [sys.executable, "-c", "raise SystemExit(0)"]


class _FakeGit:
    """Answers the checkpoint's git reads for a workspace the test describes."""

    def __init__(self, top):
        self.top = top
        self.head: str | None = "1" * 40
        self.listed: dict[str, str] = {}

    async def __call__(self, run, args):
        if args == ["rev-parse", "--show-toplevel"]:
            return None if self.top is None else os.fsencode(str(self.top)) + b"\n"
        if args[0] == "status":
            return b"".join(f"{xy} {p}".encode() + b"\0" for p, xy in self.listed.items())
        if args[:2] == ["rev-parse", "--verify"]:
            return None if self.head is None else self.head.encode() + b"\n"
        raise AssertionError(args)


class _Agent:
    """Runs *before* on each call, then emits its next queued event."""

    def __init__(self, run, events, before=None):
        self._run = run
        self._events = list(events)
        self._before = before
        self.calls: list[str] = []

    async def operate(self, *, instruction):
        self.calls.append(instruction)
        if self._before is not None:
            self._before()
        if self._events:
            await self._run.emit(self._events.pop(0))
        return "ok"


def _verdict(run):
    return _Agent(run, [CodeVerifyResult(verdict="APPROVE", rationale="ok", meets_acceptance=True)])


async def _no_diff(run):
    return ""


def _coding(git, monkeypatch, notes=None, **kw):
    eng = CodingEngine(repair_retries=0, **kw)
    monkeypatch.setattr(eng, "_git_bytes", git)
    monkeypatch.setattr(eng, "_capture_diff", _no_diff)
    run = eng.new_run(on_event=(notes.append if notes is not None else None))
    return eng, run


def _workspace(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "README").write_text("placeholder\n")
    git = _FakeGit(ws)
    # The checkpoint sits in the workspace, untracked; it is the run's own file.
    git.listed.update({"ckpt.json": "??", "ckpt.json.lock": "??"})
    return ws, git, ws / "ckpt.json"


async def _first_coding_run(ws, git, ckpt, monkeypatch):
    eng, run = _coding(git, monkeypatch, max_fix_rounds=0)

    def write_foo():
        (ws / "foo.py").write_text("x = 1\n")
        git.listed["foo.py"] = "??"

    change = ChangeProposed(summary="add foo", files_touched=["foo.py", "gone.py"], plan_ref="W-1")
    agents = {
        "plan": _Agent(run, [WorkPlanned(approach="add foo")]),
        "implement": _Agent(run, [change], before=write_foo),
        "verify": _verdict(run),
    }

    async def make(role, *, name=None, **kw):
        return agents[name]

    monkeypatch.setattr(run, "make_agent", make)
    result = await eng._run(run, "add foo", test_cmd=_FAIL, workspace=str(ws), checkpoint=str(ckpt))
    assert result.passed is False
    assert [u["unit"] for u in json.loads(ckpt.read_text())["units"]] == ["plan", "implement"]


async def _resume(
    ws, git, ckpt, monkeypatch, *, test_cmd=_PASS, agents=None, notes=None, task="add foo", **kw
):
    eng, run = _coding(git, monkeypatch, notes=notes, **kw)
    made: list = []
    agents = agents(run) if agents is not None else {"verify": _verdict(run)}

    async def make(role, *, name=None, **kw):
        made.append(name)
        return agents[name]

    monkeypatch.setattr(run, "make_agent", make)
    result = await eng._run(run, task, test_cmd=test_cmd, workspace=str(ws), checkpoint=str(ckpt))
    return result, run, made


@pytest.mark.asyncio
async def test_coding_resume_reuses_the_plan_and_the_change(tmp_path, monkeypatch):
    ws, git, ckpt = _workspace(tmp_path)
    await _first_coding_run(ws, git, ckpt, monkeypatch)
    state = json.loads(ckpt.read_text())["units"][1]["state"]
    assert state["paths"]["gone.py"] == "absent"
    assert state["paths"]["foo.py"].startswith("sha256:")
    assert "ckpt.json" not in state["paths"] and "ckpt.json.lock" not in state["paths"]
    assert state["fix_rounds"] == 0

    notes: list = []
    result, run, made = await _resume(ws, git, ckpt, monkeypatch, notes=notes)
    assert made == ["verify"]
    assert result.passed is True
    assert run.last(WorkPlanned).approach == "add foo"
    assert run.last(ChangeProposed).summary == "add foo"
    assert [n["stage"] for n in _reused(notes)] == ["plan", "implement"]


@pytest.mark.asyncio
async def test_coding_fix_round_after_a_reused_change_starts_a_fresh_implementer(
    tmp_path, monkeypatch
):
    ws, git, ckpt = _workspace(tmp_path)
    await _first_coding_run(ws, git, ckpt, monkeypatch)
    flag = tmp_path / "flag"
    flip = [
        sys.executable,
        "-c",
        f"import os,sys; p=r'{flag}'; e=os.path.exists(p); "
        "open(p,'a').close(); sys.exit(0 if e else 1)",
    ]
    implementer: list = []

    def agents(run):
        implementer.append(_Agent(run, [ChangeProposed(summary="fixed", plan_ref="W-1")]))
        return {"implement": implementer[0], "verify": _verdict(run)}

    notes: list = []
    result, run, made = await _resume(
        ws, git, ckpt, monkeypatch, test_cmd=flip, agents=agents, notes=notes, max_fix_rounds=1
    )
    assert made == ["implement", "verify"]
    assert result.passed is True
    assert "fix round 1" in implementer[0].calls[0]
    started = [n for n in notes if n.get("type") == "implementer_started"]
    assert [n["reason"] for n in started] == ["implement_reused"]


@pytest.mark.parametrize(
    ("move", "reason"),
    [
        (lambda ws, git: setattr(git, "head", "2" * 40), "HEAD is 2222"),
        (lambda ws, git: (ws / "foo.py").write_text("x = 2\n"), "moved: foo.py"),
        (lambda ws, git: (ws / "foo.py").unlink(), "moved: foo.py"),
        # Named by the change, absent when it completed, present now though git lists nothing.
        (lambda ws, git: (ws / "gone.py").write_text(""), "moved: gone.py"),
        (lambda ws, git: git.listed.update({"new.py": "??"}), "moved: new.py"),
    ],
)
@pytest.mark.asyncio
async def test_coding_resume_refuses_a_workspace_that_moved(tmp_path, monkeypatch, move, reason):
    ws, git, ckpt = _workspace(tmp_path)
    await _first_coding_run(ws, git, ckpt, monkeypatch)
    before = ckpt.read_bytes()
    move(ws, git)
    with pytest.raises(CheckpointError, match=reason) as refused:
        await _resume(ws, git, ckpt, monkeypatch, agents=lambda run: {})
    assert "changed since the implement unit completed" in str(refused.value)
    assert ckpt.read_bytes() == before


@pytest.mark.asyncio
async def test_coding_resume_refuses_a_tracked_file_edited_after_the_plan(tmp_path, monkeypatch):
    ws, git, ckpt = _workspace(tmp_path)
    eng, run = _coding(git, monkeypatch)

    async def make(role, *, name=None, **kw):
        return _Agent(run, [WorkPlanned(approach="add foo")])

    async def implementer_down(run, plan):
        raise RuntimeError("implementer down")

    monkeypatch.setattr(run, "make_agent", make)
    monkeypatch.setattr(eng, "_implement", implementer_down)
    with pytest.raises(RuntimeError, match="implementer down"):
        await eng._run(run, "add foo", test_cmd=_PASS, workspace=str(ws), checkpoint=str(ckpt))
    assert [u["unit"] for u in json.loads(ckpt.read_text())["units"]] == ["plan"]

    # README was clean when the plan completed, so the record does not name it.
    (ws / "README").write_text("edited\n")
    git.listed["README"] = " M"
    with pytest.raises(CheckpointError, match="plan unit completed; moved: README"):
        await _resume(ws, git, ckpt, monkeypatch, agents=lambda run: {})

    (ws / "README").write_text("placeholder\n")
    del git.listed["README"]

    def agents(run):
        def write_foo():
            (ws / "foo.py").write_text("x = 1\n")

        return {
            "implement": _Agent(run, [ChangeProposed(summary="add foo")], before=write_foo),
            "verify": _verdict(run),
        }

    result, _run, made = await _resume(ws, git, ckpt, monkeypatch, agents=agents)
    assert made == ["implement", "verify"]
    assert result.passed is True


@pytest.mark.asyncio
async def test_coding_does_not_record_a_change_naming_a_path_outside_the_repository(
    tmp_path, monkeypatch
):
    ws, git, ckpt = _workspace(tmp_path)
    notes: list = []
    eng, run = _coding(git, monkeypatch, notes=notes, max_fix_rounds=0)

    def write_foo():
        (ws / "foo.py").write_text("x = 1\n")
        git.listed["foo.py"] = "??"

    change = ChangeProposed(
        summary="add foo", files_touched=["foo.py", "../outside.py"], plan_ref="W-1"
    )
    agents = {
        "plan": _Agent(run, [WorkPlanned(approach="add foo")]),
        "implement": _Agent(run, [change], before=write_foo),
        "verify": _verdict(run),
    }

    async def make(role, *, name=None, **kw):
        return agents[name]

    monkeypatch.setattr(run, "make_agent", make)
    await eng._run(run, "add foo", test_cmd=_FAIL, workspace=str(ws), checkpoint=str(ckpt))
    assert [u["unit"] for u in json.loads(ckpt.read_text())["units"]] == ["plan"]
    skipped = [n for n in notes if n.get("type") == "checkpoint_unit_skipped"]
    assert [(n["unit"], n["outside_repository"]) for n in skipped] == [
        ("implement", ["../outside.py"])
    ]

    # The change's own edit is still in the workspace, so the plan cannot be reused yet.
    with pytest.raises(CheckpointError, match="plan unit completed; moved: foo.py"):
        await _resume(ws, git, ckpt, monkeypatch, agents=lambda run: {})

    (ws / "foo.py").unlink()
    del git.listed["foo.py"]

    def again(run):
        return {
            "implement": _Agent(run, [ChangeProposed(summary="add foo")], before=write_foo),
            "verify": _verdict(run),
        }

    resumed: list = []
    result, run, made = await _resume(ws, git, ckpt, monkeypatch, agents=again, notes=resumed)
    assert made == ["implement", "verify"]
    assert result.passed is True
    assert [n["stage"] for n in _reused(resumed)] == ["plan"]


@pytest.mark.asyncio
async def test_coding_resume_accepts_an_untracked_nested_repository(tmp_path, monkeypatch):
    ws, git, ckpt = _workspace(tmp_path)
    # Git lists a nested repository it does not enter with a trailing slash.
    (ws / "nested" / ".git").mkdir(parents=True)
    git.listed["nested/"] = "??"
    await _first_coding_run(ws, git, ckpt, monkeypatch)
    assert json.loads(ckpt.read_text())["units"][1]["state"]["paths"]["nested"] == "dir"

    notes: list = []
    result, _run, made = await _resume(ws, git, ckpt, monkeypatch, notes=notes)
    assert made == ["verify"]
    assert result.passed is True
    assert [n["stage"] for n in _reused(notes)] == ["plan", "implement"]


def _flip(tmp_path):
    """A test command that fails on its first run and passes on every later one."""
    flag = tmp_path / "flag"
    return [
        sys.executable,
        "-c",
        f"import os,sys; p=r'{flag}'; e=os.path.exists(p); "
        "open(p,'a').close(); sys.exit(0 if e else 1)",
    ]


async def _stop(*_args, **_kw):
    raise RuntimeError("stopped")


def _implementer_with_a_fix(run, ws, git):
    texts = iter(["x = 1\n", "x = 2\n"])

    def write_foo():
        (ws / "foo.py").write_text(next(texts))
        git.listed["foo.py"] = "??"

    return _Agent(
        run,
        [
            ChangeProposed(summary="add foo", files_touched=["foo.py"], plan_ref="W-1"),
            ChangeProposed(summary="fix foo", files_touched=["foo.py"], plan_ref="W-1"),
        ],
        before=write_foo,
    )


@pytest.mark.parametrize(
    ("rounds", "made_after", "passed"),
    [(2, ["implement", "verify"], True), (1, ["verify"], False)],
)
@pytest.mark.asyncio
async def test_coding_resume_after_a_fix_round_continues_from_the_fixed_change(
    tmp_path, monkeypatch, rounds, made_after, passed
):
    ws, git, ckpt = _workspace(tmp_path)
    eng, run = _coding(git, monkeypatch, max_fix_rounds=2)
    agents = {
        "plan": _Agent(run, [WorkPlanned(approach="add foo")]),
        "implement": _implementer_with_a_fix(run, ws, git),
    }

    async def make(role, *, name=None, **kw):
        return agents[name]

    async def judge(run, eid, subject):
        if eid == "fix-2":
            raise RuntimeError("stopped before fix round 2")
        return True

    monkeypatch.setattr(run, "make_agent", make)
    monkeypatch.setattr(eng, "judge", judge)
    with pytest.raises(RuntimeError, match="stopped before fix round 2"):
        await eng._run(run, "add foo", test_cmd=_FAIL, workspace=str(ws), checkpoint=str(ckpt))
    state = json.loads(ckpt.read_text())["units"][1]["state"]
    assert state["fix_rounds"] == 1
    assert state["paths"]["foo.py"] == path_digest(ws / "foo.py")

    implementer: list = []

    def again(run):
        implementer.append(_Agent(run, [ChangeProposed(summary="fixed", plan_ref="W-1")]))
        return {"implement": implementer[0], "verify": _verdict(run)}

    notes: list = []
    result, resumed, made = await _resume(
        ws,
        git,
        ckpt,
        monkeypatch,
        test_cmd=_flip(tmp_path),
        agents=again,
        notes=notes,
        max_fix_rounds=rounds,
    )
    summaries = [c.summary for c in resumed.events_of(ChangeProposed)]
    assert summaries[:2] == ["add foo", "fix foo"]
    assert made == made_after
    assert result.passed is passed
    if rounds == 2:
        # The one round left is round 2, on a fresh implementer.
        assert len(implementer[0].calls) == 1
        assert "fix round 2" in implementer[0].calls[0]
    else:
        exhausted = [n for n in notes if n.get("type") == "fix_exhausted"]
        assert [n["rounds"] for n in exhausted] == [1]


@pytest.mark.asyncio
async def test_coding_resume_after_a_test_left_a_file_and_the_run_stopped(tmp_path, monkeypatch):
    ws, git, ckpt = _workspace(tmp_path)
    eng, run = _coding(git, monkeypatch, max_fix_rounds=0)
    real_test = eng._test

    async def test_leaving_a_log(run, change, *, round_no):
        tests = await real_test(run, change, round_no=round_no)
        (ws / "test.log").write_text("ran\n")
        git.listed["test.log"] = "??"
        return tests

    agents = {
        "plan": _Agent(run, [WorkPlanned(approach="add foo")]),
        "implement": _implementer_with_a_fix(run, ws, git),
    }

    async def make(role, *, name=None, **kw):
        return agents[name]

    monkeypatch.setattr(run, "make_agent", make)
    monkeypatch.setattr(eng, "_test", test_leaving_a_log)
    monkeypatch.setattr(eng, "_verify", _stop)
    with pytest.raises(RuntimeError, match="stopped"):
        await eng._run(run, "add foo", test_cmd=_PASS, workspace=str(ws), checkpoint=str(ckpt))

    notes: list = []
    result, _run, made = await _resume(ws, git, ckpt, monkeypatch, notes=notes)
    assert made == ["verify"]
    assert result.passed is True
    assert [n["stage"] for n in _reused(notes)] == ["plan", "implement"]


@pytest.mark.asyncio
async def test_coding_resume_refuses_a_fix_whose_test_had_not_run(tmp_path, monkeypatch):
    ws, git, ckpt = _workspace(tmp_path)
    eng, run = _coding(git, monkeypatch, max_fix_rounds=1)
    real_test = eng._test

    async def stop_before_round_one(run, change, *, round_no):
        if round_no == 1:
            raise RuntimeError("stopped before the test of fix round 1")
        return await real_test(run, change, round_no=round_no)

    agents = {
        "plan": _Agent(run, [WorkPlanned(approach="add foo")]),
        "implement": _implementer_with_a_fix(run, ws, git),
    }

    async def make(role, *, name=None, **kw):
        return agents[name]

    monkeypatch.setattr(run, "make_agent", make)
    monkeypatch.setattr(eng, "_test", stop_before_round_one)
    with pytest.raises(RuntimeError, match="stopped before the test"):
        await eng._run(run, "add foo", test_cmd=_FAIL, workspace=str(ws), checkpoint=str(ckpt))
    assert json.loads(ckpt.read_text())["units"][1]["state"]["fix_rounds"] == 0

    with pytest.raises(CheckpointError, match="implement unit completed; moved: foo.py"):
        await _resume(ws, git, ckpt, monkeypatch, agents=lambda run: {})


@pytest.mark.parametrize(
    ("touched", "write_fails", "notice"),
    [
        (["../outside.py"], False, "checkpoint_unit_skipped"),
        (["foo.py"], True, "checkpoint_write_failed"),
    ],
)
@pytest.mark.asyncio
async def test_coding_drops_the_saved_change_when_a_fix_round_is_not_recorded(
    tmp_path, monkeypatch, touched, write_fails, notice
):
    # Fix round 1's change is not recorded, so the unit saved after the first test run
    # holds an older change and no rounds spent. A resume that reused it would spend
    # round 1 again; it must find only the plan.
    ws, git, ckpt = _workspace(tmp_path)
    notes: list = []
    eng, run = _coding(git, monkeypatch, notes=notes, max_fix_rounds=2)
    writes = iter([("foo.py", "x = 1\n"), (touched[0], "x = 2\n")])

    def write():
        name, text = next(writes)
        (ws / name).write_text(text)
        if name == "foo.py":
            git.listed["foo.py"] = "??"

    agents = {
        "plan": _Agent(run, [WorkPlanned(approach="add foo")]),
        "implement": _Agent(
            run,
            [
                ChangeProposed(summary="add foo", files_touched=["foo.py"], plan_ref="W-1"),
                ChangeProposed(summary="fix foo", files_touched=touched, plan_ref="W-1"),
            ],
            before=write,
        ),
    }

    async def make(role, *, name=None, **kw):
        return agents[name]

    async def judge(run, eid, subject):
        if eid == "fix-2":
            raise RuntimeError("stopped before fix round 2")
        return True

    if write_fails:
        real_record = StageCheckpoint.record

        def record(self, unit, events, *, state=None):
            if unit == "implement" and (state or {}).get("fix_rounds") == 1:
                raise CheckpointError(f"checkpoint {self.path} cannot be written: disk full")
            real_record(self, unit, events, state=state)

        monkeypatch.setattr(StageCheckpoint, "record", record)

    monkeypatch.setattr(run, "make_agent", make)
    monkeypatch.setattr(eng, "judge", judge)
    with pytest.raises(RuntimeError, match="stopped before fix round 2"):
        await eng._run(run, "add foo", test_cmd=_FAIL, workspace=str(ws), checkpoint=str(ckpt))
    assert [u["unit"] for u in json.loads(ckpt.read_text())["units"]] == ["plan"]
    unsaved = [
        (n["type"], n["unit"])
        for n in notes
        if n.get("type") in ("checkpoint_unit_skipped", "checkpoint_write_failed")
    ]
    assert unsaved == [(notice, "implement")]

    with pytest.raises(CheckpointError, match="plan unit completed; moved: foo.py"):
        await _resume(ws, git, ckpt, monkeypatch, agents=lambda run: {})


@pytest.mark.parametrize("removable", [True, False])
@pytest.mark.asyncio
async def test_coding_removes_the_checkpoint_when_the_older_change_cannot_be_dropped(
    tmp_path, monkeypatch, removable
):
    # The disk fills during fix round 1: its record fails, and so does the rewrite that
    # would drop the change saved after the first test run. A file left holding that
    # change would let a resume spend round 1 again.
    ws, git, ckpt = _workspace(tmp_path)
    notes: list = []
    eng, run = _coding(git, monkeypatch, notes=notes, max_fix_rounds=2)
    agents = {
        "plan": _Agent(run, [WorkPlanned(approach="add foo")]),
        "implement": _implementer_with_a_fix(run, ws, git),
    }

    async def make(role, *, name=None, **kw):
        return agents[name]

    async def judge(run, eid, subject):
        if eid == "fix-2":
            raise RuntimeError("stopped before fix round 2")
        return True

    full = {"on": False}
    real_record = StageCheckpoint.record
    real_write = StageCheckpoint._write
    real_unlink = Path.unlink

    def record(self, unit, events, *, state=None):
        if unit == "implement" and (state or {}).get("fix_rounds") == 1:
            full["on"] = True
        real_record(self, unit, events, state=state)

    def write(self):
        if full["on"]:
            raise CheckpointError(f"checkpoint {self.path} cannot be written: disk full")
        real_write(self)

    def unlink(self, missing_ok=False):
        if not removable and self == ckpt:
            raise PermissionError(1, "Operation not permitted")
        real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(StageCheckpoint, "record", record)
    monkeypatch.setattr(StageCheckpoint, "_write", write)
    monkeypatch.setattr(Path, "unlink", unlink)
    monkeypatch.setattr(run, "make_agent", make)
    monkeypatch.setattr(eng, "judge", judge)
    failed = [("checkpoint_write_failed", "implement")] * 2

    if not removable:
        with pytest.raises(CheckpointError, match="cannot be removed: Operation not permitted"):
            await eng._run(run, "add foo", test_cmd=_FAIL, workspace=str(ws), checkpoint=str(ckpt))
        assert [(n["type"], n["unit"]) for n in notes if "unit" in n and "error" in n] == failed
        return

    with pytest.raises(RuntimeError, match="stopped before fix round 2"):
        await eng._run(run, "add foo", test_cmd=_FAIL, workspace=str(ws), checkpoint=str(ckpt))
    assert not ckpt.exists()
    assert [(n["type"], n["unit"]) for n in notes if "unit" in n and "error" in n] == failed
    assert [n["path"] for n in notes if n.get("type") == "checkpoint_removed"] == [str(ckpt)]

    full["on"] = False

    def again(run):
        return {
            "plan": _Agent(run, [WorkPlanned(approach="add foo")]),
            "implement": _Agent(run, [ChangeProposed(summary="add foo", plan_ref="W-1")]),
            "verify": _verdict(run),
        }

    resumed: list = []
    result, _run, made = await _resume(ws, git, ckpt, monkeypatch, agents=again, notes=resumed)
    assert made == ["plan", "implement", "verify"]
    assert _reused(resumed) == []
    assert result.passed is True


@pytest.mark.parametrize(
    ("name", "status", "refused"),
    [
        (".ckpt.json.k3j9x_q.tmp", "??", False),
        # A tracked file of the same shape is the workspace's, not the run's.
        (".ckpt.json.k3j9x_q.tmp", " M", True),
        (".ckpt.json.k3j9x_q.tmp", "A ", True),
        # The random part is never empty, and the prefix and suffix do not overlap.
        (".ckpt.json..tmp", "??", True),
        (".ckpt.json.tmp", "??", True),
        ("sub/.ckpt.json.k3j9x_q.tmp", "??", True),
        (".ckpt.json.k3j9x_q.tmp.bak", "??", True),
        (".other.json.k3j9x_q.tmp", "??", True),
    ],
)
@pytest.mark.asyncio
async def test_coding_resume_ignores_only_the_checkpoints_own_temp_file(
    tmp_path, monkeypatch, name, status, refused
):
    ws, git, ckpt = _workspace(tmp_path)
    await _first_coding_run(ws, git, ckpt, monkeypatch)
    # A hard kill between the temp file's creation and its rename leaves it behind.
    (ws / name).parent.mkdir(parents=True, exist_ok=True)
    (ws / name).write_text("{")
    git.listed[name] = status
    if refused:
        with pytest.raises(CheckpointError, match=f"moved: {re.escape(name)}"):
            await _resume(ws, git, ckpt, monkeypatch, agents=lambda run: {})
    else:
        result, _run, made = await _resume(ws, git, ckpt, monkeypatch)
        assert made == ["verify"]
        assert result.passed is True


@pytest.mark.asyncio
async def test_coding_resume_ignores_a_temp_file_the_checkpoint_writer_left(tmp_path, monkeypatch):
    ws, git, ckpt = _workspace(tmp_path)
    written: list[str] = []
    real_mkstemp = checkpoint_module.tempfile.mkstemp

    def mkstemp(*args, **kwargs):
        fd, name = real_mkstemp(*args, **kwargs)
        if os.path.basename(name).startswith(f".{ckpt.name}."):
            written.append(name)
        return fd, name

    monkeypatch.setattr(checkpoint_module.tempfile, "mkstemp", mkstemp)
    await _first_coding_run(ws, git, ckpt, monkeypatch)
    monkeypatch.setattr(checkpoint_module.tempfile, "mkstemp", real_mkstemp)
    assert written
    # The name the writer really made, left behind as a hard kill before its rename would.
    Path(written[-1]).write_text("{")
    git.listed[Path(os.path.relpath(written[-1], ws)).as_posix()] = "??"
    result, _run, made = await _resume(ws, git, ckpt, monkeypatch)
    assert made == ["verify"]
    assert result.passed is True


@pytest.mark.parametrize("value", [-1, "1", True, 1.5, None])
@pytest.mark.asyncio
async def test_coding_refuses_an_implement_unit_with_a_bad_fix_round_count(
    tmp_path, monkeypatch, value
):
    ws, git, ckpt = _workspace(tmp_path)
    await _first_coding_run(ws, git, ckpt, monkeypatch)
    doc = json.loads(ckpt.read_text())
    doc["units"][1]["state"]["fix_rounds"] = value
    ckpt.write_text(json.dumps(doc))
    with pytest.raises(CheckpointError, match="not a change this engine recorded"):
        await _resume(ws, git, ckpt, monkeypatch, agents=lambda run: {})


@pytest.mark.parametrize(
    "key", ["/etc/hosts", "../outside.py", "a/../README", "./README", "", "out/x"]
)
@pytest.mark.asyncio
async def test_coding_refuses_a_recorded_path_outside_the_repository(tmp_path, monkeypatch, key):
    ws, git, ckpt = _workspace(tmp_path)
    await _first_coding_run(ws, git, ckpt, monkeypatch)
    (ws / "out").symlink_to(tmp_path, target_is_directory=True)
    doc = json.loads(ckpt.read_text())
    doc["units"][1]["state"]["paths"][key] = "absent"
    ckpt.write_text(json.dumps(doc))

    def unread(top, names):
        raise AssertionError(f"read {sorted(names)}")

    monkeypatch.setattr(coding_module, "_path_states", unread)
    with pytest.raises(CheckpointError, match="records paths outside the repository") as refused:
        await _resume(ws, git, ckpt, monkeypatch, agents=lambda run: {})
    assert repr(key) in str(refused.value)


def test_a_link_at_the_lock_path_is_refused(tmp_path):
    path = tmp_path / "ckpt.json"
    target = tmp_path / "elsewhere"
    (tmp_path / "ckpt.json.lock").symlink_to(target)
    with pytest.raises(CheckpointError, match="cannot be locked"):
        _store(path).open()
    assert not target.exists()


@pytest.mark.asyncio
async def test_coding_refuses_a_checkpoint_outside_a_git_working_tree(tmp_path, monkeypatch):
    ws, git, ckpt = _workspace(tmp_path)
    git.top = None
    with pytest.raises(CheckpointError, match="is not a git working tree"):
        await _resume(ws, git, ckpt, monkeypatch, agents=lambda run: {})
    assert not ckpt.exists()


@pytest.mark.asyncio
async def test_coding_refuses_a_checkpoint_for_another_task(tmp_path, monkeypatch):
    ws, git, ckpt = _workspace(tmp_path)
    await _first_coding_run(ws, git, ckpt, monkeypatch)
    with pytest.raises(CheckpointError, match="different input"):
        await _resume(ws, git, ckpt, monkeypatch, agents=lambda run: {}, task="add bar")


def _git(ws, *args):
    subprocess.run(["git", *args], cwd=str(ws), check=True, capture_output=True)


@pytest.mark.asyncio
async def test_coding_guard_reads_a_real_repository(tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    ws.mkdir()
    _git(ws, "init")
    _git(ws, "config", "user.email", "test@example.com")
    _git(ws, "config", "user.name", "Test")
    (ws / "README").write_text("placeholder\n")
    (ws / "old name.txt").write_text("text\n")
    _git(ws, "add", "README", "old name.txt")
    _git(ws, "commit", "-m", "init", "--no-gpg-sign")
    _git(ws, "mv", "old name.txt", "new name.txt")
    # An untracked nested repository, which git lists as a directory it does not enter.
    (ws / "nested").mkdir()
    _git(ws / "nested", "init")
    ckpt = tmp_path / "ckpt.json"

    eng = CodingEngine(repair_retries=0)
    run = eng.new_run()

    async def make(role, *, name=None, **kw):
        return _Agent(run, [WorkPlanned(approach="add foo")])

    async def implementer_down(run, plan):
        raise RuntimeError("implementer down")

    monkeypatch.setattr(run, "make_agent", make)
    monkeypatch.setattr(eng, "_implement", implementer_down)
    with pytest.raises(RuntimeError, match="implementer down"):
        await eng._run(run, "add foo", test_cmd=_PASS, workspace=str(ws), checkpoint=str(ckpt))
    paths = json.loads(ckpt.read_text())["units"][0]["state"]["paths"]
    assert set(paths) == {"new name.txt", "old name.txt", "nested"}
    assert paths["old name.txt"] == "absent"
    assert paths["nested"] == "dir"

    def reopen():
        again = CodingEngine(repair_retries=0)
        resumed = again.new_run()
        resumed.task_text, resumed.experiment_ref, resumed.workspace = "add foo", "", str(ws)

        async def opened():
            store = await again._open_checkpoint(resumed, ckpt)
            store.close()

        return opened()

    await reopen()
    (ws / "README").write_text("edited\n")
    with pytest.raises(CheckpointError, match="moved: README"):
        await reopen()


# -- inputs changed during the run ----------------------------------------------


def _settings():
    return {"task": "t", "models": {"plan": "a", "implement": "b"}}


def _input_store(path, settings) -> StageCheckpoint:
    # The same mapping every time, so a change made in place is what the store must see.
    return StageCheckpoint(path, engine="test", inputs=lambda: settings, event_types=(_Ev,))


@pytest.mark.parametrize("digest", [None, "d1"])
def test_a_checkpoint_takes_exactly_one_of_digest_and_inputs(tmp_path, digest):
    inputs = None if digest is None else _settings
    with pytest.raises(TypeError, match="exactly one of digest and inputs"):
        StageCheckpoint(
            tmp_path / "ckpt.json", engine="test", digest=digest, inputs=inputs, event_types=()
        )


def test_a_checkpoint_made_from_inputs_saves_nothing_once_they_change(tmp_path):
    path = tmp_path / "ckpt.json"
    settings = _settings()
    store = _input_store(path, settings).open()
    try:
        assert store.digest == input_digest(_settings())
        store.check()
        store.record("a", [_Ev(text="one")])
        assert store.inputs_changed is None
        settings["models"]["plan"] = "c"
        settings["task"] = "u"
        reason = "saves no further unit: models.plan, task changed after the run opened it"
        with pytest.raises(CheckpointError, match=re.escape(f"checkpoint {path} {reason}")):
            store.record("b", [_Ev(text="two")])
        assert store.inputs_changed == reason
        # Put back, the refusal stands: a unit that finished in between may have run
        # under the changed setting.
        settings.update(_settings())
        with pytest.raises(CheckpointError, match=re.escape(reason)):
            store.record("b", [_Ev(text="two")])
        # Dropping a unit records nothing, so it is still written.
        store.discard(["a"])
    finally:
        store.close()
    doc = json.loads(path.read_text())
    assert doc["input_digest"] == input_digest(_settings())
    assert doc["units"] == []


def test_a_closed_checkpoint_does_not_check_its_inputs(tmp_path):
    settings = _settings()
    store = _input_store(tmp_path / "ckpt.json", settings).open()
    store.close()
    settings["task"] = "u"
    store.check()
    assert store.inputs_changed is None


@pytest.mark.parametrize(
    ("change", "named"),
    [
        (lambda s: s.update(pack={"plan": {"model": "m"}}), "pack"),
        (lambda s: s["models"].pop("implement"), "models.implement"),
        (lambda s: s["models"].update(verify="v"), "models.verify"),
        (lambda s: s.update(task={"text": "t"}), "task"),
        (lambda s: s.update(models="one"), "models"),
    ],
)
def test_a_changed_input_is_named_by_its_key(tmp_path, change, named):
    settings = _settings()
    store = _input_store(tmp_path / "ckpt.json", settings).open()
    try:
        change(settings)
        with pytest.raises(CheckpointError, match=re.escape(f": {named} changed after")):
            store.check()
    finally:
        store.close()


def test_record_unit_reports_a_changed_input_once_and_saves_nothing_more(tmp_path):
    path = tmp_path / "ckpt.json"
    settings = _settings()
    store = _input_store(path, settings).open()
    notes: list = []

    class _Run:
        _checkpoint = store

        def notify(self, kind, **data):
            notes.append((kind, data))

    run = _Run()
    try:
        assert check_inputs(run) is True
        assert record_unit(run, "a", [_Ev(text="one")]) is True
        settings["task"] = "u"
        assert record_unit(run, "b", [_Ev(text="two")]) is False
        assert check_inputs(run) is False
        assert record_unit(run, "c", [_Ev(text="three")]) is False
    finally:
        store.close()
    reason = f"checkpoint {path} saves no further unit: task changed after the run opened it"
    assert notes == [("checkpoint_inputs_changed", {"error": reason})]
    assert [u["unit"] for u in json.loads(path.read_text())["units"]] == ["a"]


def test_check_inputs_passes_a_run_without_a_checkpoint():
    class _Run:
        def notify(self, kind, **data):
            raise AssertionError(kind)

    assert check_inputs(_Run()) is True


def _changed(notes):
    return [n["error"] for n in notes if n.get("type") == "checkpoint_inputs_changed"]


@pytest.mark.asyncio
async def test_coding_saves_no_unit_after_a_setting_changes_during_the_run(tmp_path, monkeypatch):
    ws, git, ckpt = _workspace(tmp_path)
    notes: list = []
    eng, run = _coding(git, monkeypatch, notes=notes, max_fix_rounds=0)

    def change_the_model_and_write_foo():
        eng.models["implement"] = "provider/another-model"
        (ws / "foo.py").write_text("x = 1\n")
        git.listed["foo.py"] = "??"

    change = ChangeProposed(summary="add foo", files_touched=["foo.py"], plan_ref="W-1")
    agents = {
        "plan": _Agent(run, [WorkPlanned(approach="add foo")]),
        "implement": _Agent(run, [change], before=change_the_model_and_write_foo),
        "verify": _verdict(run),
    }

    async def make(role, *, name=None, **kw):
        return agents[name]

    monkeypatch.setattr(run, "make_agent", make)
    await eng._run(run, "add foo", test_cmd=_FAIL, workspace=str(ws), checkpoint=str(ckpt))
    assert [u["unit"] for u in json.loads(ckpt.read_text())["units"]] == ["plan"]
    (error,) = _changed(notes)
    assert error.endswith("saves no further unit: models.implement changed after the run opened it")
    assert not [n for n in notes if n.get("type") == "checkpoint_write_failed"]


@pytest.mark.asyncio
async def test_review_saves_no_unit_after_a_setting_changes_during_the_run(tmp_path):
    dims = ("correctness",)
    path = tmp_path / "ckpt.json"
    notes: list = []
    eng = ReviewEngine(dimensions=dims)
    run = eng.new_run(on_event=notes.append)
    events = {"review-correctness": DimensionClean(dimension="correctness", rationale="checked")}
    make = _review_make(run, events, [])

    async def make_after_a_change(role, *, name=None, **kw):
        if name == "review-correctness":
            eng.efforts["verdict"] = "high"
        return await make(role, name=name, **kw)

    run.make_agent = make_after_a_change
    await eng._run(run, "ARTIFACT", checkpoint=str(path))
    assert json.loads(path.read_text())["units"] == []
    (error,) = _changed(notes)
    assert error.endswith("saves no further unit: efforts.verdict changed after the run opened it")


@pytest.mark.asyncio
async def test_an_agent_built_after_a_setting_changes_reports_it_first(tmp_path, monkeypatch):
    # A change put back before the next save is still seen, by the agent built under it.
    dims = ("correctness",)
    eng = ReviewEngine(dimensions=dims)
    notes: list = []
    run = eng.new_run(on_event=notes.append)
    store = eng._open_checkpoint(tmp_path / "ckpt.json", "ARTIFACT", dims)
    run._checkpoint = store

    class _Stop(Exception):
        pass

    def stop(role):
        raise _Stop(role)

    monkeypatch.setattr(engine_module, "_refuse_stage_deny_read", stop)
    try:
        with pytest.raises(_Stop):
            await run.make_agent(eng.reviewer_role)
        assert _changed(notes) == []
        eng.model = "provider/another-model"
        with pytest.raises(_Stop):
            await run.make_agent(eng.reviewer_role)
        eng.model = None
        assert record_unit(run, "review:correctness", []) is False
    finally:
        store.close()
    (error,) = _changed(notes)
    assert "models.review, models.verdict, models.verify changed" in error
