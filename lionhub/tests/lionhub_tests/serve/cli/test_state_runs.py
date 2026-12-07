# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""``li state runs list`` and ``li state runs remove``: finding and removing run directories."""

from __future__ import annotations

import json
import os
import time
import uuid
from pathlib import Path

import pytest

from lionagi.ln.concurrency import run_async
from lionhub.orchestration.flow.checkpoint import (
    RUN_LEASE_FILENAME,
    RunLeaseHeldError,
    hold_run_lease,
)
from lionhub.serve.cli import _state_runs
from lionhub.serve.cli.main import main
from lionhub.state.db import StateDB
from tests._state_path_fixtures import temp_db_path as temp_db_path
from tests._state_seed import seed_progression_session

DAY = 86_400.0


@pytest.fixture
def runs_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, temp_db_path: Path) -> Path:
    root = tmp_path / "runs"
    root.mkdir()
    monkeypatch.setattr("lionhub.orchestration.runs.RUNS_ROOT", root)
    return root


def _run_dir(root: Path, *, manifest: dict | None = None, run_id: str | None = None) -> Path:
    run_id = run_id or f"run-{uuid.uuid4().hex[:12]}"
    path = root / run_id
    (path / "artifacts" / "op").mkdir(parents=True)
    (path / "artifacts" / "op" / "response.md").write_text("done")
    (path / "checkpoint.json").write_text("{}")
    if manifest is not None:
        (path / "run.json").write_text(json.dumps({"run_id": run_id, **manifest}))
    return path


def _seed_sessions(run_id: str, *rows: dict) -> None:
    async def seed() -> None:
        async with StateDB() as db:
            for row in rows:
                await seed_progression_session(
                    db,
                    id=str(uuid.uuid4()),
                    progression_id=str(uuid.uuid4()),
                    run_id=run_id,
                    started_at=row.get("ended_at") or time.time(),
                    **row,
                )

    run_async(seed())


def _tree(root: Path) -> list[str]:
    return sorted(str(p.relative_to(root)) for p in root.rglob("*"))


def _remove(run_id: str) -> int:
    return main(["state", "runs", "remove", run_id])


# ── remove: what is refused, and that a refusal touches nothing ──────────────


def test_a_finished_run_is_removed_and_nothing_else_is(runs_root, capsys):
    keep = _run_dir(runs_root, manifest={"status": "running"})
    gone = _run_dir(runs_root)
    _seed_sessions(gone.name, {"status": "completed", "ended_at": time.time() - DAY})
    before = [entry for entry in _tree(runs_root) if not entry.startswith(gone.name)]

    assert _remove(gone.name) == 0

    assert not os.path.lexists(gone)
    assert _tree(runs_root) == before
    assert keep.is_dir()
    assert gone.name in capsys.readouterr().out


@pytest.mark.parametrize("root_exists", [True, False], ids=["root", "no-root"])
def test_removing_an_absent_id_leaves_the_runs_root_unchanged(
    tmp_path, monkeypatch, temp_db_path, capsys, root_exists
):
    root = tmp_path / "runs"
    monkeypatch.setattr("lionhub.orchestration.runs.RUNS_ROOT", root)
    if root_exists:
        _run_dir(root, manifest={"status": "completed"})
    before = _tree(tmp_path)

    assert _remove("run-that-was-never-made") == 1

    assert _tree(tmp_path) == before
    assert "run-that-was-never-made" in capsys.readouterr().err


def test_a_prefix_of_a_run_id_is_refused(runs_root, capsys):
    run = _run_dir(runs_root, manifest={"status": "completed"})
    before = _tree(runs_root)

    assert _remove(run.name[:-3]) == 1

    assert _tree(runs_root) == before


@pytest.mark.parametrize("run_id", ["..", ".", "a/b", ""])
def test_an_id_that_is_not_a_single_directory_name_is_refused(runs_root, run_id):
    _run_dir(runs_root, manifest={"status": "completed"})
    before = _tree(runs_root.parent)

    assert _remove(run_id) == 1

    assert _tree(runs_root.parent) == before


def test_a_link_named_as_a_run_is_refused_and_its_target_kept(runs_root, tmp_path, capsys):
    target = _run_dir(tmp_path / "elsewhere", manifest={"status": "completed"})
    (runs_root / target.name).symlink_to(target, target_is_directory=True)
    before = _tree(tmp_path)

    assert _remove(target.name) == 1

    assert _tree(tmp_path) == before
    assert (target / "checkpoint.json").exists()


def test_a_file_named_as_a_run_is_refused(runs_root, capsys):
    (runs_root / "run-file").write_text("not a run")

    assert _remove("run-file") == 1

    assert (runs_root / "run-file").read_text() == "not a run"
    assert "not a directory" in capsys.readouterr().err


def test_a_running_session_is_refused_with_its_status_and_the_verb_that_settles_it(
    runs_root, capsys
):
    run = _run_dir(runs_root, manifest={"status": "completed"})
    _seed_sessions(
        run.name,
        {"status": "completed", "ended_at": time.time() - DAY},
        {"status": "running"},
    )
    before = _tree(runs_root)

    assert _remove(run.name) == 1

    assert _tree(runs_root) == before
    err = capsys.readouterr().err
    assert "'running'" in err
    assert "li state doctor" in err


def test_the_manifest_decides_only_when_the_store_has_no_row(runs_root):
    finished = _run_dir(runs_root, manifest={"status": "failed", "ended_at": time.time()})
    running = _run_dir(runs_root, manifest={"status": "running"})

    assert _remove(finished.name) == 0
    assert _remove(running.name) == 1

    assert not os.path.lexists(finished)
    assert (running / "checkpoint.json").exists()


@pytest.mark.parametrize(
    "manifest",
    [None, "{not json", json.dumps(["completed"]), json.dumps({"status": None})],
    ids=["absent", "malformed", "not-an-object", "no-status"],
)
def test_a_run_nothing_records_a_status_for_is_refused_as_unknown(runs_root, capsys, manifest):
    run = _run_dir(runs_root)
    if manifest is not None:
        (run / "run.json").write_text(manifest)
    before = _tree(runs_root)

    assert _remove(run.name) == 1

    assert _tree(runs_root) == before
    assert "unknown" in capsys.readouterr().err


def test_a_manifest_that_names_another_run_is_not_read_as_this_ones(runs_root):
    run = _run_dir(runs_root)
    (run / "run.json").write_text(json.dumps({"run_id": "other", "status": "completed"}))

    assert _remove(run.name) == 1

    assert (run / "checkpoint.json").exists()


def test_a_store_that_will_not_open_refuses_the_removal(runs_root, monkeypatch, capsys):
    import contextlib

    from lionhub.serve.cli.machine import REASON_UNREADABLE, unavailable

    run = _run_dir(runs_root, manifest={"status": "completed"})

    @contextlib.asynccontextmanager
    async def refusing_store():
        yield None, unavailable(REASON_UNREADABLE, "state.db: OperationalError")

    monkeypatch.setattr("lionhub.serve.cli.machine.readonly_state_db", refusing_store)

    assert _remove(run.name) == 1

    assert (run / "checkpoint.json").exists()
    assert "OperationalError" in capsys.readouterr().err


def test_a_run_whose_lease_is_held_is_refused(runs_root, capsys):
    run = _run_dir(runs_root, manifest={"status": "completed"})

    with hold_run_lease(run):
        before = _tree(runs_root)
        assert _remove(run.name) == 1
        assert _tree(runs_root) == before

    assert "another process" in capsys.readouterr().err


# ── remove: the order of the end, and what a failure leaves ──────────────────


def test_the_lease_file_is_unlinked_while_held_and_before_the_directory(runs_root, monkeypatch):
    run = _run_dir(runs_root, manifest={"status": "completed"})
    lease = run / RUN_LEASE_FILENAME
    seen: list[str] = []
    real_unlink, real_rmdir = os.unlink, os.rmdir

    def unlink(path, *args, **kwargs):
        if Path(path) == lease:
            # Everything else is already gone and the lease is still held.
            assert sorted(os.listdir(run)) == [RUN_LEASE_FILENAME]
            with pytest.raises(RunLeaseHeldError), hold_run_lease(run):
                pass
            seen.append("unlink")
        return real_unlink(path, *args, **kwargs)

    def rmdir(path, *args, **kwargs):
        if Path(path) == run:
            seen.append("rmdir")
        return real_rmdir(path, *args, **kwargs)

    monkeypatch.setattr(_state_runs.os, "unlink", unlink)
    monkeypatch.setattr(_state_runs.os, "rmdir", rmdir)

    assert _remove(run.name) == 0

    assert seen == ["unlink", "rmdir"]
    assert not os.path.lexists(run)


def test_a_start_that_writes_into_the_directory_before_rmdir_is_reported(
    runs_root, monkeypatch, capsys
):
    run = _run_dir(runs_root, manifest={"status": "completed"})
    real_rmdir = os.rmdir

    def rmdir(path, *args, **kwargs):
        if Path(path) == run:
            (run / RUN_LEASE_FILENAME).write_text("")
        return real_rmdir(path, *args, **kwargs)

    monkeypatch.setattr(_state_runs.os, "rmdir", rmdir)

    assert _remove(run.name) == 1

    assert "recreated by a concurrent start" in capsys.readouterr().err
    assert (run / RUN_LEASE_FILENAME).exists()


def test_a_start_that_recreates_the_directory_after_rmdir_is_reported(
    runs_root, monkeypatch, capsys
):
    run = _run_dir(runs_root, manifest={"status": "completed"})
    real_rmdir = os.rmdir

    def rmdir(path, *args, **kwargs):
        result = real_rmdir(path, *args, **kwargs)
        if Path(path) == run:
            run.mkdir()
        return result

    monkeypatch.setattr(_state_runs.os, "rmdir", rmdir)

    assert _remove(run.name) == 1

    assert "recreated by a concurrent start" in capsys.readouterr().err


def test_a_failure_part_way_names_what_is_left_and_keeps_the_lease_file(
    runs_root, monkeypatch, capsys
):
    run = _run_dir(runs_root, manifest={"status": "completed"})
    real_rmtree = _state_runs.shutil.rmtree

    def rmtree(path, *args, **kwargs):
        if Path(path).name == "artifacts":
            raise PermissionError(13, "Permission denied", str(path))
        return real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(_state_runs.shutil, "rmtree", rmtree)

    assert _remove(run.name) == 1

    err = capsys.readouterr().err
    assert "artifacts" in err
    assert "Permission denied" in err
    assert sorted(os.listdir(run)) == ["artifacts", RUN_LEASE_FILENAME]


def test_a_link_inside_the_run_is_removed_without_touching_its_target(runs_root, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("keep")
    run = _run_dir(runs_root, manifest={"status": "completed"})
    (run / "artifacts" / "link").symlink_to(outside, target_is_directory=True)
    (run / "top-link").symlink_to(outside, target_is_directory=True)

    assert _remove(run.name) == 0

    assert not os.path.lexists(run)
    assert (outside / "keep.txt").read_text() == "keep"


# ── list ────────────────────────────────────────────────────────────────────


def test_the_listing_prints_its_population_first_and_only_older_runs(runs_root, capsys):
    now = time.time()
    old = _run_dir(runs_root, manifest={"status": "completed", "ended_at": now - 10 * DAY})
    young = _run_dir(runs_root, manifest={"status": "completed", "ended_at": now - DAY})
    stored = _run_dir(runs_root, manifest={"status": "running"})
    _seed_sessions(stored.name, {"status": "failed", "ended_at": now - 20 * DAY})
    (runs_root / "stray-file").write_text("")

    assert main(["state", "runs", "list", "--older-than", "7"]) == 0

    lines = capsys.readouterr().out.splitlines()
    assert lines[0].startswith("3 run directories scanned")
    assert "2 older than 7 days" in lines[0]
    body = "\n".join(lines[1:])
    assert old.name in body and stored.name in body
    assert young.name not in body
    stored_line = next(line for line in lines if stored.name in line)
    assert "failed" in stored_line and "store" in stored_line


def test_an_empty_listing_still_states_what_it_scanned(runs_root, capsys):
    _run_dir(runs_root, manifest={"status": "completed", "ended_at": time.time()})

    assert main(["state", "runs", "list", "--older-than", "30"]) == 0

    out = capsys.readouterr().out
    assert out.splitlines()[0].startswith("1 run directory scanned")
    assert "0 older than 30 days" in out


def test_a_runs_root_that_is_not_a_directory_exits_non_zero(tmp_path, monkeypatch, temp_db_path):
    root = tmp_path / "runs"
    root.write_text("")
    monkeypatch.setattr("lionhub.orchestration.runs.RUNS_ROOT", root)

    assert main(["state", "runs", "list"]) == 1


def test_a_missing_runs_root_lists_nothing_and_creates_nothing(
    tmp_path, monkeypatch, temp_db_path, capsys
):
    root = tmp_path / "runs"
    monkeypatch.setattr("lionhub.orchestration.runs.RUNS_ROOT", root)

    assert main(["state", "runs", "list"]) == 0

    assert not root.exists()
    assert capsys.readouterr().out.startswith("0 run directories scanned")


def test_a_negative_age_is_refused(runs_root):
    with pytest.raises(SystemExit) as exc:
        main(["state", "runs", "list", "--older-than", "-1"])
    assert exc.value.code == 2
