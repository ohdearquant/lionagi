# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Where the project-settings search stops when no search root is set."""

from __future__ import annotations

import os

import pytest
import yaml

import lionagi._paths as paths_module
from lionagi._settings import find_project_settings_file


def _settings_file(directory):
    return directory / ".lionagi" / "settings.yaml"


def _write_settings(directory):
    path = _settings_file(directory)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump({"notify": {}}), encoding="utf-8")
    return path


@pytest.fixture
def scratch(tmp_path, monkeypatch):
    """A temporary directory with no repository above it and no account home around it."""
    monkeypatch.delenv("LIONAGI_PROJECT_SEARCH_ROOT", raising=False)
    monkeypatch.setattr(paths_module, "_account_home", lambda: None)
    holders = [str(parent) for parent in tmp_path.parents if os.path.lexists(parent / ".git")]
    assert not holders, f"a directory above the test's temporary directory holds .git: {holders}"
    return tmp_path


def test_a_repository_root_bounds_the_search(scratch):
    _write_settings(scratch)
    repo = scratch / "repo"
    (repo / ".git").mkdir(parents=True)
    work = repo / "a" / "b"
    work.mkdir(parents=True)

    # The settings file above the repository is not read from inside it.
    assert find_project_settings_file(work) is None
    inner = _write_settings(repo)
    assert find_project_settings_file(work) == inner


def test_a_git_file_makes_a_worktree_or_a_submodule_its_own_bound(scratch):
    superproject = scratch / "super"
    (superproject / ".git").mkdir(parents=True)
    _write_settings(superproject)
    submodule = superproject / "vendor" / "sub"
    submodule.mkdir(parents=True)
    (submodule / ".git").write_text("gitdir: ../../.git/modules/sub\n", encoding="utf-8")
    work = submodule / "src"
    work.mkdir()

    assert find_project_settings_file(work) is None
    # Outside the submodule the superproject's file is still the nearest.
    assert find_project_settings_file(superproject / "vendor") == _settings_file(superproject)


def test_inside_the_account_home_with_no_repository_the_home_bounds_the_search(
    scratch, monkeypatch
):
    home = scratch / "home"
    home.mkdir()
    monkeypatch.setattr(paths_module, "_account_home", lambda: home)
    _write_settings(scratch)
    project = home / "notes"
    work = project / "a" / "b"
    work.mkdir(parents=True)

    # The file above the home is not read; one between the run and the home is.
    assert find_project_settings_file(work) is None
    found = _write_settings(project)
    assert find_project_settings_file(work) == found


def test_outside_any_repository_and_the_home_only_the_run_directory_is_read(scratch):
    _write_settings(scratch)
    work = scratch / "work"
    work.mkdir()

    assert find_project_settings_file(work) is None
    assert find_project_settings_file(scratch) == _settings_file(scratch)


def test_a_search_root_of_slash_reaches_every_parent(scratch, monkeypatch):
    found = _write_settings(scratch)
    work = scratch / "a" / "b"
    work.mkdir(parents=True)
    monkeypatch.setenv("LIONAGI_PROJECT_SEARCH_ROOT", "/")

    assert find_project_settings_file(work).resolve() == found.resolve()
