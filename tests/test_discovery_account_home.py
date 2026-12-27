"""The account home's own `.lionagi` is user-level configuration, never a project directory.

Discovery finds project `.lionagi` directories by walking up from the working
directory. From a checkout below the account's home that walk reached the
account's own `.lionagi`, so a run that redirected HOME still read the real
profiles, MCP configuration and settings. These tests build a synthetic account
home and point the password-database lookup at it.
"""

import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from lionagi import _paths


def _lionagi(root: Path, *, mcp: bool = False, settings: str | None = None) -> Path:
    directory = root / ".lionagi"
    (directory / "agents").mkdir(parents=True, exist_ok=True)
    if mcp:
        (directory / ".mcp.json").write_text('{"mcpServers": {}}')
    if settings is not None:
        (directory / "settings.yaml").write_text(settings)
    return directory


def _stub_git_root(monkeypatch, root: Path, cwd: Path, *, returncode: int = 0) -> None:
    def _run(args, **kwargs):
        assert args == ["git", "rev-parse", "--show-toplevel"]
        assert kwargs["cwd"] == str(cwd)
        stdout = f"{root}\n" if returncode == 0 else ""
        return subprocess.CompletedProcess(args, returncode, stdout=stdout, stderr="")

    monkeypatch.setattr(_paths.subprocess, "run", _run)


@pytest.fixture
def layout(tmp_path, monkeypatch):
    """top/ holds acct/ (the account home), which holds work/repo/; HOME is safe/."""
    account_home_lookup = _paths._account_home
    root = tmp_path.resolve()
    top = root / "top"
    acct = top / "acct"
    work = acct / "work"
    repo = work / "repo"
    repo.mkdir(parents=True)
    safe = root / "safe"
    safe.mkdir()
    monkeypatch.setattr(_paths, "_account_home", lambda: acct)
    monkeypatch.setenv("HOME", str(safe))
    monkeypatch.setenv("LIONAGI_HOME", str(safe / ".lionagi"))
    monkeypatch.chdir(repo)
    return SimpleNamespace(
        root=root,
        top=top,
        acct=acct,
        work=work,
        repo=repo,
        safe=safe,
        account_home_lookup=account_home_lookup,
    )


def _found(layout) -> list[Path]:
    # Only what the test built: a stray `.lionagi` above the temporary root is not under test.
    return [d for d in _paths.find_lionagi_dirs() if layout.root in d.parents]


def _password_database_home() -> Path:
    import pwd

    try:
        return Path(pwd.getpwuid(os.getuid()).pw_dir)
    except KeyError:
        pytest.skip("no password entry for uid")


@pytest.mark.skipif(not hasattr(os, "getuid"), reason="no password database on this platform")
def test_the_account_home_comes_from_the_password_database_not_from_home():
    expected = _password_database_home()
    assert _paths._account_home() == expected
    # The suite runs under a HOME of its own, so the two must differ here.
    assert Path.home() != expected


@pytest.mark.skipif(not hasattr(os, "getuid"), reason="no password database on this platform")
def test_password_database_home_skips_when_uid_is_missing(monkeypatch):
    import pwd

    def _no_entry(uid):
        raise KeyError(f"getpwuid(): uid not found: {uid}")

    monkeypatch.setattr(pwd, "getpwuid", _no_entry)

    with pytest.raises(pytest.skip.Exception, match="no password entry for uid"):
        _password_database_home()


def test_an_account_home_that_is_the_git_root_adds_no_project_directory(layout, monkeypatch):
    _stub_git_root(monkeypatch, layout.acct, layout.repo)
    _lionagi(layout.acct)

    assert _paths._find_git_root(layout.repo) == layout.acct
    assert _found(layout) == []


def test_the_account_home_is_recognised_by_identity_not_spelling(layout, monkeypatch):
    acct_dir = _lionagi(layout.acct)
    alias = layout.root / "alias"
    alias.symlink_to(layout.acct, target_is_directory=True)
    # The password database names the home through a symlink; the walk meets the real path.
    monkeypatch.setattr(_paths, "_account_home", lambda: alias)

    assert acct_dir not in _found(layout)


def test_account_directories_are_recognised_by_case_variant(layout):
    _lionagi(layout.acct)
    home_variant = layout.acct.with_name(layout.acct.name.swapcase())
    if home_variant == layout.acct or not home_variant.is_dir():
        pytest.skip("filesystem does not resolve case variants to the same directory")

    assert _paths.is_account_home(home_variant)
    assert _paths.is_account_lionagi_dir(home_variant / ".LIONAGI")


def test_a_project_lionagi_that_links_to_the_account_one_is_excluded(layout):
    acct_dir = _lionagi(layout.acct)
    (layout.work / ".lionagi").symlink_to(acct_dir, target_is_directory=True)
    project = _lionagi(layout.repo)

    assert _found(layout) == [project]


def test_the_user_level_directory_follows_home_not_lionagi_home(layout, monkeypatch):
    first = _lionagi(layout.root / "first")
    second = _lionagi(layout.root / "second")
    monkeypatch.setenv("LIONAGI_HOME", str(_lionagi(layout.root / "runs")))

    monkeypatch.setenv("HOME", str(first.parent))
    assert _found(layout) == [first]
    monkeypatch.setenv("HOME", str(second.parent))
    assert _found(layout) == [second]


def test_under_the_real_home_the_account_lionagi_comes_once_and_last(layout, monkeypatch):
    monkeypatch.setenv("HOME", str(layout.acct))
    monkeypatch.setenv("LIONAGI_HOME", str(layout.acct / ".lionagi"))
    repo_dir = _lionagi(layout.repo)
    work_dir = _lionagi(layout.work)
    acct_dir = _lionagi(layout.acct)
    top_dir = _lionagi(layout.top)
    (layout.repo / "pkg").mkdir()
    monkeypatch.chdir(layout.repo / "pkg")
    _stub_git_root(monkeypatch, layout.repo, layout.repo / "pkg")

    assert _paths._find_git_root(Path.cwd()) == layout.repo

    # A directory above the account home now precedes it: the account's own is user-level.
    assert _found(layout) == [repo_dir, work_dir, top_dir, acct_dir]
