# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""The state store, the last-branch pointer and the teams directory read ``LIONAGI_HOME`` when
they are used. A relative home is refused before anything is read or made, an absolute home gives
the path under it, and a value a caller set on the module attribute is used as it is."""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy.engine import make_url

from lionagi import _paths
from lionhub.orchestration import runs, state_store
from lionhub.serve.cli import team
from lionhub.state import db as db_mod

RELATIVE_HOME = Path("relative-home")


@pytest.fixture(autouse=True)
def _work(tmp_path, monkeypatch) -> Path:
    """Run from an empty directory with no store URL configured."""
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    if db_mod.settings.LIONAGI_STATE_DB_URL is not None:
        pytest.skip("a store URL is configured, so the default store path is not read")
    return work


def _opened_store() -> Path:
    return Path(make_url(db_mod.StateDB().url).database)


def _store_file() -> Path | None:
    return db_mod.state_db_file()


def _route_store() -> Path:
    return Path(state_store.store_path())


def _load_last_branch() -> object:
    return runs.load_last_branch()


def _teams_root() -> Path:
    return team.teams_root()


def _teams_dir() -> Path:
    return team._teams_dir()


def _team_listing() -> object:
    return team._machine_list_data()


REFUSERS = {
    "state-store-open": _opened_store,
    "state-store-file": _store_file,
    "state-store-route": _route_store,
    "last-branch-load": _load_last_branch,
    "teams-root": _teams_root,
    "teams-dir": _teams_dir,
    "teams-listing": _team_listing,
}


@pytest.mark.parametrize("consumer", sorted(REFUSERS))
def test_a_relative_home_is_refused_before_anything_is_read_or_made(consumer, monkeypatch, _work):
    monkeypatch.setattr(_paths, "LIONAGI_HOME", RELATIVE_HOME)
    with pytest.raises(_paths.LionagiHomeRelativeError) as caught:
        REFUSERS[consumer]()
    assert str(caught.value).startswith("LIONAGI_HOME is 'relative-home', a relative path")
    assert not (_work / RELATIVE_HOME).exists()


def test_a_relative_home_writes_no_last_branch_pointer(monkeypatch, _work):
    monkeypatch.setattr(_paths, "LIONAGI_HOME", RELATIVE_HOME)
    runs.save_last_branch_pointer("run-1", "branch-1")
    assert not (_work / RELATIVE_HOME).exists()


ABSOLUTE_PATHS = {
    "state-store-open": (_opened_store, "state.db"),
    "state-store-file": (_store_file, "state.db"),
    "state-store-route": (_route_store, "state.db"),
    "teams-root": (_teams_root, "teams"),
    "teams-dir": (_teams_dir, "teams"),
}


@pytest.mark.parametrize("consumer", sorted(ABSOLUTE_PATHS))
def test_an_absolute_home_gives_the_path_under_it(consumer, monkeypatch, tmp_path):
    home = tmp_path / "home"
    monkeypatch.setattr(_paths, "LIONAGI_HOME", home)
    reader, leaf = ABSOLUTE_PATHS[consumer]
    assert reader() == home / leaf


def test_an_absolute_home_holds_the_last_branch_pointer(monkeypatch, tmp_path):
    home = tmp_path / "home"
    monkeypatch.setattr(_paths, "LIONAGI_HOME", home)
    runs.save_last_branch_pointer("run-1", "branch-1")
    assert (home / "last_branch.json").is_file()
    assert runs.load_last_branch() == ("run-1", "branch-1")


def test_a_value_set_on_the_module_is_used_as_it_is(monkeypatch, tmp_path):
    monkeypatch.setattr(_paths, "LIONAGI_HOME", RELATIVE_HOME)
    store = tmp_path / "elsewhere" / "state.db"
    pointer = tmp_path / "elsewhere" / "last_branch.json"
    teams = tmp_path / "elsewhere" / "teams"
    monkeypatch.setattr(db_mod, "DEFAULT_DB_PATH", store)
    monkeypatch.setattr(runs, "_LAST_BRANCH_POINTER", pointer)
    monkeypatch.setattr(team, "TEAMS_DIR", teams)
    assert db_mod.state_db_file() == store
    assert _opened_store() == store
    assert team.teams_root() == teams
    runs.save_last_branch_pointer("run-2", "branch-2")
    assert runs.load_last_branch() == ("run-2", "branch-2")
    assert pointer.is_file()
