"""Where lionagi reads its user settings file, and when it refuses to read none."""

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from lionagi._errors import ConfigurationError
from lionagi.plugins._toml import toml_text
from lionagi.plugins._user_settings import locked_user_settings, read_user_settings
from lionagi.settings import (
    LionagiHomeNotAbsoluteError,
    SettingsError,
    SettingsLocationError,
    user_settings_path,
)


@pytest.fixture
def homes(tmp_path, monkeypatch):
    """The settings file under HOME and the one of LIONAGI_HOME. Both directories are there, and neither file."""
    files = tmp_path / "home" / ".lionagi" / "settings.toml", tmp_path / "chosen" / "settings.toml"
    for file in files:
        file.parent.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("LIONAGI_HOME", str(tmp_path / "chosen"))
    monkeypatch.chdir(tmp_path)
    return files


@pytest.fixture(params=[True, False], ids=["lionagi-home", "home"])
def entry(request, homes, monkeypatch):
    """The settings file in force: that of LIONAGI_HOME, beside a file under HOME, or that of HOME."""
    under_home, chosen = homes
    if request.param:
        _write(under_home, {"from": "home"})
        return chosen
    monkeypatch.delenv("LIONAGI_HOME")
    return under_home


def _write(path, data):
    path.write_text(toml_text(data), encoding="utf-8")


def _lock():
    with locked_user_settings() as data:
        data["from"] = "lock"


EACH_WAY = (user_settings_path, read_user_settings, _lock)


def test_the_file_in_force_is_read_alone(entry):
    _write(entry, {"from": "entry"})
    assert user_settings_path() == entry
    assert read_user_settings() == {"from": "entry"}
    _lock()
    assert read_user_settings() == {"from": "lock"}


def test_no_file_anywhere_is_no_settings(homes):
    assert user_settings_path() == homes[1]
    assert read_user_settings() == {}


def test_a_leading_tilde_is_expanded(homes, monkeypatch):
    monkeypatch.setenv("LIONAGI_HOME", "~/.lionagi")
    assert user_settings_path() == homes[0]


@pytest.mark.parametrize("linked", [False, True], ids=["file", "dangling-link"])
def test_a_chosen_home_without_a_file_is_refused_while_home_has_one(homes, linked):
    there, missing = homes
    if linked:
        there.symlink_to("nothing")
    else:
        there.write_text("[kept_private]")
    for read in EACH_WAY:
        with pytest.raises(SettingsLocationError) as refused:
            read()
        assert (refused.value.path, refused.value.home_path) == (missing, there)
        message = str(refused.value)
        assert str(missing) in message and str(there) in message
        assert "kept_private" not in message
    assert user_settings_path(check=False) == homes[1]
    assert not homes[1].exists()


@pytest.mark.parametrize("value", [".lionagi", "chosen", "./chosen", "../chosen"])
def test_a_relative_home_is_refused_though_its_file_is_there(homes, monkeypatch, value):
    monkeypatch.setenv("LIONAGI_HOME", value)
    _write(homes[1], {"kept_private": {}})
    before = homes[1].read_bytes()
    for read in EACH_WAY:
        with pytest.raises(LionagiHomeNotAbsoluteError) as refused:
            read()
        assert isinstance(refused.value, SettingsLocationError)
        assert isinstance(refused.value, ConfigurationError)
        assert (refused.value.value, refused.value.path) == (value, Path(value) / "settings.toml")
        assert refused.value.home_path == homes[0]
        assert repr(value) in str(refused.value) and "kept_private" not in str(refused.value)
    assert user_settings_path(check=False) == Path(value) / "settings.toml"
    assert homes[1].read_bytes() == before


def test_a_relative_home_directory_makes_no_file_of_a_project_the_users(homes, monkeypatch):
    monkeypatch.setenv("HOME", ".")
    monkeypatch.delenv("LIONAGI_HOME")
    monkeypatch.chdir(homes[0].parent.parent)
    _write(homes[0], {"trusted_plugins": {"theirs": {}}})
    before = homes[0].read_bytes()
    for read in EACH_WAY:
        with pytest.raises(
            LionagiHomeNotAbsoluteError, match=r"\(HOME\) is set to '\.'"
        ) as refused:
            read()
        assert refused.value.path == refused.value.home_path == Path(".lionagi/settings.toml")
    assert homes[0].read_bytes() == before

    monkeypatch.setenv("LIONAGI_HOME", str(homes[1].parent))  # an absolute one is enough
    _write(homes[1], {"from": "chosen"})
    assert read_user_settings() == {"from": "chosen"}


@pytest.mark.parametrize("raw", [b"plugins: {}\n", b"a = 1\na = 2\n", b"a = '\xff'\n"])
def test_a_file_that_is_not_toml_is_refused_by_name_and_kept(homes, raw):
    homes[1].write_bytes(raw)
    for read in (read_user_settings, _lock):
        with pytest.raises(ConfigurationError, match=re.escape(str(homes[1]))):
            read()
    assert homes[1].read_bytes() == raw


def test_a_value_without_a_toml_form_leaves_the_file_as_it_was(homes):
    _write(homes[1], {"plugins": {"greeter": {"enabled": False}}})
    before = homes[1].read_bytes()
    with pytest.raises(ValueError, match="plugins.other: TOML has no form for NoneType"):
        with locked_user_settings() as data:
            data["plugins"]["other"] = None
    assert homes[1].read_bytes() == before


@pytest.mark.parametrize("kind", ["dangling-link", "directory", "unreadable-file"])
def test_an_entry_that_is_there_and_no_readable_file_is_refused(entry, kind):
    if kind == "dangling-link":
        entry.symlink_to("nothing")
    elif kind == "directory":
        entry.mkdir()
    elif os.geteuid() == 0:
        pytest.skip("root reads a file whatever its mode")
    else:
        entry.touch(mode=0)
    assert user_settings_path() == entry
    with pytest.raises(SettingsError, match=re.escape(str(entry))) as refused:
        read_user_settings()
    assert isinstance(refused.value.__cause__, OSError)


@pytest.mark.parametrize("linked", [False, True], ids=["named", "linked"])
def test_a_first_write_between_the_two_checks_is_not_refused_when_both_name_one_file(
    homes, tmp_path, monkeypatch, linked
):
    chosen = homes[0].parent
    if linked:
        chosen = tmp_path / "linked"
        chosen.symlink_to(homes[0].parent, target_is_directory=True)
    monkeypatch.setenv("LIONAGI_HOME", str(chosen))
    lexists = os.path.lexists

    def another_writes_after_the_first_check(path):
        found = lexists(path)
        if Path(path) == chosen / "settings.toml" and not found:
            _write(homes[0], {})
        return found

    monkeypatch.setattr(os.path, "lexists", another_writes_after_the_first_check)
    assert user_settings_path() == chosen / "settings.toml"
    assert homes[0].is_file()


@pytest.mark.parametrize(("value", "home"), [("", "~/.lionagi"), ("~/other", "~/other")])
def test_the_home_of_a_new_process_is_expanded_and_an_empty_value_is_none(homes, value, home):
    line = "from lionagi._paths import LIONAGI_HOME; print(LIONAGI_HOME)"
    env = {**os.environ, "LIONAGI_HOME": value, "PYTHONPATH": os.pathsep.join(sys.path)}
    out = subprocess.check_output([sys.executable, "-c", line], env=env, text=True)
    assert out.strip() == str(Path(home).expanduser())
