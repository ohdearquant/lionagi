# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""`li o flow` / `li o fanout` (and `li play`, which expands into `li o flow`)
share `setup_orchestration()` as their one setup helper. A nonexistent --cwd
must fail fast there, before any imodel/branch/run is built, instead of
silently reaching a provider spawn.
"""

from __future__ import annotations

import pytest

from lionagi._errors import ConfigurationError
from lionhub.serve.cli.orchestrate._orchestration import setup_orchestration


@pytest.mark.asyncio
async def test_setup_orchestration_rejects_nonexistent_cwd_before_any_setup(monkeypatch, tmp_path):
    """A nonexistent --cwd must raise before build_imodel_from_spec/allocate_run
    ever run — i.e. before any provider is spawned or run record created."""
    import lionhub.serve.cli.orchestrate._orchestration as orch_mod

    def _boom_build_imodel(*a, **kw):
        raise AssertionError(
            "build_imodel_from_spec must not be reached — cwd validation must fire first"
        )

    def _boom_allocate_run(*a, **kw):
        raise AssertionError("allocate_run must not be reached — cwd validation must fire first")

    monkeypatch.setattr(orch_mod, "build_imodel_from_spec", _boom_build_imodel)
    monkeypatch.setattr(orch_mod, "allocate_run", _boom_allocate_run)

    bad_cwd = str(tmp_path / "nonexistent-workspace")

    with pytest.raises(ConfigurationError) as exc_info:
        await setup_orchestration(
            pattern_name="Fanout",
            model_spec="claude",
            agent_name=None,
            save_dir=None,
            cwd=bad_cwd,
            yolo=False,
            verbose=False,
            effort=None,
            theme=None,
        )

    msg = str(exc_info.value)
    assert bad_cwd in msg
    assert "--cwd" in msg


@pytest.mark.asyncio
async def test_setup_orchestration_rejects_cwd_that_is_a_file(monkeypatch, tmp_path):
    f = tmp_path / "im-a-file.txt"
    f.write_text("x")

    with pytest.raises(ConfigurationError) as exc_info:
        await setup_orchestration(
            pattern_name="Flow",
            model_spec="claude",
            agent_name=None,
            save_dir=None,
            cwd=str(f),
            yolo=False,
            verbose=False,
            effort=None,
            theme=None,
        )
    assert "not a directory" in str(exc_info.value)


@pytest.mark.asyncio
async def test_setup_orchestration_none_cwd_is_unaffected(monkeypatch):
    """cwd=None (no --cwd given) must not be rejected by the cwd check — it
    must carry on into the rest of setup.

    This used to be shown by falling through to a 'model spec required' error.
    A call naming neither an agent nor a model now resolves to the orchestrator
    profile rather than refusing, so that error is no longer reachable here and
    cannot serve as the marker. Stop the call at the first thing built instead,
    which proves the same point: cwd validation let a cwd=None call through.

    The call names a model so that nothing here depends on which agent profiles
    happen to exist on the machine running the test.
    """
    import lionhub.serve.cli.orchestrate._orchestration as orch_mod

    class _ReachedBuild(Exception):
        pass

    def _stop(*a, **kw):
        raise _ReachedBuild

    monkeypatch.setattr(orch_mod, "build_imodel_from_spec", _stop)

    with pytest.raises(_ReachedBuild):
        await setup_orchestration(
            pattern_name="Flow",
            model_spec="claude",
            agent_name=None,
            save_dir=None,
            cwd=None,
            yolo=False,
            verbose=False,
            effort=None,
            theme=None,
        )


class _ReachedBuild(Exception):
    pass


def _runs_root_under(monkeypatch, tmp_path):
    """A runs directory at ``tmp_path/home/runs``, and setup stopped at its first model build;
    a run allocated at all fails the test."""
    import lionhub.serve.cli.orchestrate._orchestration as orch_mod
    from lionhub.orchestration import runs

    home = tmp_path / "home"
    runs_root = home / "runs"
    runs_root.mkdir(parents=True)
    monkeypatch.setattr(runs, "RUNS_ROOT", runs_root)

    def _stop(*a, **kw):
        raise _ReachedBuild

    def _boom_allocate_run(*a, **kw):
        raise AssertionError("a run was allocated")

    monkeypatch.setattr(orch_mod, "build_imodel_from_spec", _stop)
    monkeypatch.setattr(orch_mod, "allocate_run", _boom_allocate_run)
    return home, runs_root


async def _setup(cwd, save_dir=None):
    await setup_orchestration(
        pattern_name="Flow",
        model_spec="claude",
        agent_name=None,
        save_dir=save_dir,
        cwd=cwd,
        yolo=False,
        verbose=False,
        effort=None,
        theme=None,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("which", ["holds", "is", "link", "current"])
async def test_a_project_directory_holding_the_runs_directory_is_refused(
    monkeypatch, tmp_path, which
):
    """Every CLI worker may write the project directory, so one that is or holds the runs
    directory is refused before any model is built, through a link to it too, and when it is
    the current directory because no --cwd was given."""
    home, runs_root = _runs_root_under(monkeypatch, tmp_path)
    cwd = {"holds": home, "is": runs_root, "link": tmp_path / "to-home", "current": None}[which]
    if which == "link":
        cwd.symlink_to(home, target_is_directory=True)
    if which == "current":
        monkeypatch.chdir(home)

    with pytest.raises(ConfigurationError) as exc_info:
        await _setup(None if cwd is None else str(cwd))

    message = str(exc_info.value)
    assert "the project directory" in message
    assert "runs directory" in message


@pytest.mark.asyncio
async def test_a_save_directory_holding_the_runs_directory_is_refused(monkeypatch, tmp_path):
    home, _ = _runs_root_under(monkeypatch, tmp_path)
    project = tmp_path / "project"
    project.mkdir()

    with pytest.raises(ConfigurationError) as exc_info:
        await _setup(str(project), save_dir=str(home))

    assert "the --save directory" in str(exc_info.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("which", ["holds", "is", "save-through-link", "runs-through-link"])
async def test_a_save_directory_not_made_yet_over_the_runs_directory_is_refused(
    monkeypatch, tmp_path, which
):
    """Neither the --save directory nor the runs directory exists yet, so only their
    resolved spellings can be compared, and they are, a link on either side resolved."""
    _runs_root_under(monkeypatch, tmp_path)
    from lionhub.orchestration import runs

    (tmp_path / "new").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "new", target_is_directory=True)
    runs_root, save_dir = {
        "holds": (tmp_path / "absent" / "runs", tmp_path / "absent"),
        "is": (tmp_path / "absent" / "runs", tmp_path / "absent" / "runs"),
        "save-through-link": (tmp_path / "new" / "runs", tmp_path / "link" / "runs"),
        "runs-through-link": (tmp_path / "link" / "runs", tmp_path / "new" / "runs"),
    }[which]
    monkeypatch.setattr(runs, "RUNS_ROOT", runs_root)
    project = tmp_path / "project"
    project.mkdir()

    with pytest.raises(ConfigurationError) as exc_info:
        await _setup(str(project), save_dir=str(save_dir))

    assert "the --save directory" in str(exc_info.value)


@pytest.mark.asyncio
async def test_another_spelling_of_a_directory_holding_the_runs_directory_is_refused(
    monkeypatch, tmp_path
):
    """On a case-insensitive volume another case names the same directory, and resolving the
    path keeps the case it was given, so the directory is compared by identity."""
    home, _ = _runs_root_under(monkeypatch, tmp_path)
    other = home.with_name(home.name.upper())
    if not other.exists():
        pytest.skip("the volume is case-sensitive")

    with pytest.raises(ConfigurationError):
        await _setup(str(other))


@pytest.mark.asyncio
async def test_directories_beside_or_inside_the_runs_directory_are_not_refused(
    monkeypatch, tmp_path
):
    """A project beside the runs directory, and a --save directory inside it, which is a
    run's own, pass the check and reach the first model build."""
    _, runs_root = _runs_root_under(monkeypatch, tmp_path)
    project = tmp_path / "project"
    project.mkdir()

    with pytest.raises(_ReachedBuild):
        await _setup(str(project), save_dir=str(runs_root / "some-run" / "artifacts"))
