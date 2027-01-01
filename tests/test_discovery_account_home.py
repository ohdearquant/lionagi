"""Which `.lionagi` directories are found, and that the account home's own is never one of a project.

From a checkout below the account's home, the walk up from the working directory reaches the account's
own `.lionagi`. A run that is given another HOME must not read it.
"""

import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from lionagi import _paths


def _lionagi(root):
    directory = root / ".lionagi"
    directory.mkdir(parents=True)
    return directory


@pytest.fixture
def layout(tmp_path, monkeypatch):
    """top/ holds acct/ (the account home), which holds work/repo/; HOME is safe/."""
    root = tmp_path.resolve()
    acct = root / "top" / "acct"
    made = SimpleNamespace(
        root=root, top=acct.parent, acct=acct, work=acct / "work", repo=acct / "work" / "repo"
    )
    made.repo.mkdir(parents=True)
    monkeypatch.setattr(_paths, "_account_home", lambda: acct)
    monkeypatch.setenv("HOME", str(root / "safe"))
    monkeypatch.chdir(made.repo)
    return made


@pytest.fixture
def git_root(monkeypatch):
    def use(root):
        def run(args, **kwargs):
            assert args == ["git", "rev-parse", "--show-toplevel"]
            assert kwargs["cwd"] == os.getcwd()
            return subprocess.CompletedProcess(args, 0, stdout=f"{root}\n", stderr="")

        monkeypatch.setattr(_paths.subprocess, "run", run)

    return use


def _found(layout):
    # Only what the test built: a stray `.lionagi` above the temporary root is not under test.
    return [d for d in _paths.find_lionagi_dirs() if layout.root in d.parents]


def test_the_account_home_comes_from_the_password_database_not_from_home(monkeypatch):
    pwd = pytest.importorskip("pwd")
    homes = {"/a/home": Path("/a/home"), "": None, "relative": None}
    for home, expected in homes.items():
        monkeypatch.setattr(pwd, "getpwuid", lambda uid, home=home: SimpleNamespace(pw_dir=home))
        assert _paths._account_home() == expected
    monkeypatch.setattr(pwd, "getpwuid", {}.__getitem__)  # no entry for the uid
    assert _paths._account_home() is None
    assert not _paths.is_account_lionagi_dir(Path.home() / ".lionagi")


def test_an_account_home_that_is_the_git_root_adds_no_project_directory(layout, git_root):
    git_root(layout.acct)
    _lionagi(layout.acct)
    assert _found(layout) == []


def test_the_account_home_may_be_named_through_a_link(layout, monkeypatch):
    _lionagi(layout.acct)
    alias = layout.root / "alias"
    alias.symlink_to(layout.acct, target_is_directory=True)
    monkeypatch.setattr(_paths, "_account_home", lambda: alias)
    assert _found(layout) == []


def test_a_link_in_a_project_to_the_account_directory_is_left_out(layout):
    (layout.work / ".lionagi").symlink_to(_lionagi(layout.acct), target_is_directory=True)
    project = _lionagi(layout.repo)
    assert _found(layout) == [project]


def test_the_account_home_may_be_named_in_another_case(layout):
    _lionagi(layout.acct)
    variant = layout.acct.with_name("ACCT")
    if not variant.is_dir():
        pytest.skip("the filesystem tells the two cases apart")
    assert _paths.is_account_lionagi_dir(variant / ".LIONAGI")


def test_the_user_level_directory_follows_home_not_lionagi_home(layout, monkeypatch):
    monkeypatch.setenv("LIONAGI_HOME", str(_lionagi(layout.root / "runs")))
    for name in ("first", "second"):
        directory = _lionagi(layout.root / name)
        monkeypatch.setenv("HOME", str(layout.root / name))
        assert _found(layout) == [directory]
        assert _paths.is_user_lionagi_dir(directory)


def test_the_git_root_comes_first_and_the_users_own_last(layout, monkeypatch, git_root):
    monkeypatch.setenv("HOME", str(layout.acct))
    inner = layout.repo / "pkg"
    places = [layout.repo, inner, layout.work, layout.top, layout.acct]
    expected = [_lionagi(place) for place in places]
    monkeypatch.chdir(inner)
    git_root(layout.repo)
    assert _found(layout) == expected
