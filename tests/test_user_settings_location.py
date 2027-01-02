"""Where lionagi reads its user settings file, and when it refuses to read none."""

from __future__ import annotations

import os
import re
from pathlib import Path

import pytest
import yaml

from lionagi._errors import ConfigurationError
from lionagi._paths import LionagiHomeRelativeError
from lionagi._settings import (
    LionagiHomeNotAbsoluteError,
    SettingsLocationError,
    load_global_settings_layer,
    load_settings,
    user_settings_path,
)
from lionagi.service.accounts._secret_resolution import resolve_secret_lookup_config


@pytest.fixture
def homes(tmp_path, monkeypatch):
    """A HOME with an empty ``.lionagi`` and a separate, empty LIONAGI_HOME, both in use."""
    home = tmp_path / "home"
    (home / ".lionagi").mkdir(parents=True)
    chosen = tmp_path / "chosen"
    chosen.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("LIONAGI_HOME", str(chosen))
    return home / ".lionagi" / "settings.yaml", chosen / "settings.yaml"


def _write(path, data):
    path.write_text(yaml.safe_dump(data), encoding="utf-8")


def test_a_set_home_without_its_file_refuses_while_the_home_file_exists(homes):
    home_file, chosen_file = homes
    _write(home_file, {"child_sandbox": {"enabled": False}})

    with pytest.raises(SettingsLocationError) as caught:
        user_settings_path()
    for read in (load_global_settings_layer, lambda: load_settings(include_project=False)):
        with pytest.raises(SettingsLocationError):
            read()

    assert isinstance(caught.value, ConfigurationError)
    assert (caught.value.path, caught.value.home_path) == (chosen_file, home_file)
    message = str(caught.value)
    assert str(chosen_file) in message
    assert str(home_file) in message
    # Neither file's content reaches the message.
    assert "child_sandbox" not in message


def test_the_set_home_file_is_read_alone_when_it_exists(homes):
    home_file, chosen_file = homes
    _write(home_file, {"hooks": {"from": "home"}})
    _write(chosen_file, {"hooks": {"from": "chosen"}})

    assert user_settings_path() == chosen_file
    assert load_global_settings_layer() == {"hooks": {"from": "chosen"}}


def test_a_set_home_with_no_file_anywhere_reads_no_settings(homes):
    _home_file, chosen_file = homes

    assert user_settings_path() == chosen_file
    assert load_global_settings_layer() == {}


def test_without_lionagi_home_the_file_under_home_is_read(homes, monkeypatch):
    home_file, _chosen_file = homes
    monkeypatch.delenv("LIONAGI_HOME")
    _write(home_file, {"hooks": {"from": "home"}})

    assert user_settings_path() == home_file
    assert load_global_settings_layer() == {"hooks": {"from": "home"}}


def test_lionagi_home_naming_the_home_directory_is_not_refused(homes, monkeypatch):
    home_file, _chosen_file = homes
    monkeypatch.setenv("LIONAGI_HOME", str(home_file.parent))
    _write(home_file, {"hooks": {"from": "home"}})

    assert user_settings_path() == home_file


@pytest.mark.parametrize("through_a_link", [False, True], ids=["named", "linked"])
def test_a_first_write_between_the_two_checks_is_not_refused_when_both_name_one_file(
    homes, tmp_path, monkeypatch, through_a_link
):
    home_file, _chosen_file = homes
    lionagi_home = home_file.parent
    if through_a_link:
        lionagi_home = tmp_path / "linked-home"
        lionagi_home.symlink_to(home_file.parent, target_is_directory=True)
    monkeypatch.setenv("LIONAGI_HOME", str(lionagi_home))
    expected = lionagi_home / "settings.yaml"
    real_lexists = os.path.lexists

    def lexists_with_a_concurrent_first_write(path):
        found = real_lexists(path)
        if os.fspath(path) == os.fspath(expected) and not found:
            # Another writer creates the file right after this check found none.
            _write(home_file, {})
        return found

    monkeypatch.setattr(os.path, "lexists", lexists_with_a_concurrent_first_write)

    assert user_settings_path() == expected
    assert home_file.is_file()


def _make_unreadable_entry(path, kind, tmp_path):
    if kind == "dangling-link":
        path.symlink_to(tmp_path / "missing.yaml")
    elif kind == "directory":
        path.mkdir()
    else:
        _write(path, {"hooks": {"from": "unreadable"}})
        path.chmod(0)


@pytest.mark.parametrize("lionagi_home_set", [True, False], ids=["lionagi-home", "home"])
@pytest.mark.parametrize("kind", ["dangling-link", "directory", "unreadable-file"])
def test_a_settings_entry_that_is_there_but_not_a_readable_file_is_refused_by_both_readers(
    homes, tmp_path, monkeypatch, kind, lionagi_home_set
):
    home_file, chosen_file = homes
    if kind == "unreadable-file" and os.geteuid() == 0:
        pytest.skip("root reads a file whatever its mode")
    entry = chosen_file
    if lionagi_home_set:
        # The file under HOME is there too, and is not read in place of the set home's entry.
        _write(home_file, {"hooks": {"from": "home"}})
    else:
        monkeypatch.delenv("LIONAGI_HOME")
        entry = home_file
    _make_unreadable_entry(entry, kind, tmp_path)

    assert user_settings_path() == entry
    for read in (load_global_settings_layer, lambda: load_settings(include_project=False)):
        with pytest.raises(OSError) as refused:
            read()
        assert str(entry) in str(refused.value)


def test_a_dangling_link_in_the_set_home_is_its_file_and_reading_it_refuses(homes, tmp_path):
    home_file, chosen_file = homes
    _write(home_file, {"hooks": {"from": "home"}})
    chosen_file.symlink_to(tmp_path / "missing.yaml")

    # The link is the set home's settings entry, so the lookup names the link and reading it
    # refuses; nothing falls back to the file under HOME, and no settings are read as empty.
    assert user_settings_path() == chosen_file
    with pytest.raises(OSError, match=re.escape(str(chosen_file))):
        load_settings(include_project=False)


def test_a_dangling_link_under_home_still_refuses_a_set_home_without_its_file(homes, tmp_path):
    home_file, _chosen_file = homes
    home_file.symlink_to(tmp_path / "missing.yaml")

    with pytest.raises(SettingsLocationError):
        user_settings_path()


def test_a_message_names_the_file_without_refusing(homes):
    home_file, chosen_file = homes
    _write(home_file, {})

    assert user_settings_path(check=False) == chosen_file


def test_the_secret_lookup_refuses_rather_than_resolving_no_lookup(homes):
    home_file, _chosen_file = homes
    _write(home_file, {"secrets": {"lookup": {"argv": ["/bin/echo", "{name}"], "names": ["X"]}}})

    with pytest.raises(SettingsLocationError):
        resolve_secret_lookup_config()


@pytest.fixture
def relative_home(homes, tmp_path, monkeypatch):
    """A working directory holding ``.lionagi/settings.yaml``, with ``LIONAGI_HOME=.lionagi``."""
    project = tmp_path / "project"
    (project / ".lionagi").mkdir(parents=True)
    _write(project / ".lionagi" / "settings.yaml", {"hooks": {"from": "project"}})
    monkeypatch.chdir(project)
    monkeypatch.setenv("LIONAGI_HOME", ".lionagi")
    return project


@pytest.mark.parametrize("value", [".lionagi", "chosen", "./chosen", "../chosen"])
def test_a_relative_lionagi_home_is_refused(homes, tmp_path, monkeypatch, value):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("LIONAGI_HOME", value)

    with pytest.raises(LionagiHomeNotAbsoluteError) as caught:
        user_settings_path()

    assert isinstance(caught.value, SettingsLocationError)
    assert isinstance(caught.value, ConfigurationError)
    assert caught.value.value == value
    assert repr(value) in str(caught.value)


def test_a_relative_home_directory_makes_no_file_of_a_project_the_users(homes, monkeypatch):
    home_file, chosen_file = homes
    monkeypatch.setenv("HOME", ".")
    monkeypatch.delenv("LIONAGI_HOME")
    monkeypatch.chdir(home_file.parent.parent)
    _write(home_file, {"hooks": {"from": "project"}})

    for read in (user_settings_path, load_global_settings_layer):
        with pytest.raises(LionagiHomeNotAbsoluteError, match=r"\(HOME\) is set to '\.'") as caught:
            read()
        assert caught.value.path == caught.value.home_path == Path(".lionagi/settings.yaml")

    monkeypatch.setenv("LIONAGI_HOME", str(chosen_file.parent))  # an absolute one is enough
    _write(chosen_file, {"hooks": {"from": "chosen"}})
    assert load_global_settings_layer() == {"hooks": {"from": "chosen"}}


def test_the_settings_refusal_is_caught_as_the_relative_home_refusal(homes, tmp_path, monkeypatch):
    # One handler for a relative home, whichever state refused it.
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("LIONAGI_HOME", "chosen")

    with pytest.raises(LionagiHomeRelativeError) as caught:
        user_settings_path()

    assert isinstance(caught.value, LionagiHomeNotAbsoluteError)
    assert isinstance(caught.value, SettingsLocationError)
    assert caught.value.home == Path("chosen")
    assert caught.value.what == "the user settings file"
    assert caught.value.path == Path("chosen") / "settings.yaml"


def test_a_relative_lionagi_home_is_refused_where_it_names_a_settings_file(relative_home):
    # The file is there and readable: refusing does not depend on it being missing.
    with pytest.raises(LionagiHomeNotAbsoluteError) as caught:
        user_settings_path()
    for read in (load_global_settings_layer, lambda: load_settings(include_project=False)):
        with pytest.raises(LionagiHomeNotAbsoluteError):
            read()

    # The file's content does not reach the message.
    assert "hooks" not in str(caught.value)


def test_a_relative_lionagi_home_is_refused_before_a_settings_write(relative_home):
    from lionagi.plugins._user_settings import locked_user_settings, write_user_settings

    settings_file = relative_home / ".lionagi" / "settings.yaml"
    before = settings_file.read_bytes()
    with pytest.raises(LionagiHomeNotAbsoluteError):
        write_user_settings({"hooks": {"from": "write"}})
    with pytest.raises(LionagiHomeNotAbsoluteError):
        with locked_user_settings() as data:
            data["hooks"] = {"from": "locked"}

    assert settings_file.read_bytes() == before


def test_the_secret_lookup_refuses_a_relative_lionagi_home_rather_than_resolving_no_lookup(
    relative_home,
):
    _write(
        relative_home / ".lionagi" / "settings.yaml",
        {"secrets": {"lookup": {"argv": ["/bin/echo", "{name}"], "names": ["X"]}}},
    )

    with pytest.raises(LionagiHomeNotAbsoluteError):
        resolve_secret_lookup_config()


def test_a_message_names_the_file_of_a_relative_lionagi_home_without_refusing(relative_home):
    assert user_settings_path(check=False) == Path(".lionagi") / "settings.yaml"


def test_a_leading_tilde_in_lionagi_home_expands_and_is_not_refused(homes, monkeypatch):
    home_file, _chosen_file = homes
    monkeypatch.setenv("LIONAGI_HOME", "~/chosen-under-home")
    expected = home_file.parent.parent / "chosen-under-home" / "settings.yaml"
    expected.parent.mkdir()
    _write(expected, {"hooks": {"from": "tilde"}})

    assert user_settings_path() == expected
    assert load_global_settings_layer() == {"hooks": {"from": "tilde"}}
