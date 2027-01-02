# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""The settings: where each is read from and which source wins, what a dotenv file can hold, and the secrets."""

import pytest
from pydantic import SecretStr, ValidationError

from lionagi._paths import LIONAGI_HOME
from lionagi.config import AppSettings, settings

MODEL = "LIONAGI_CHAT_MODEL"


@pytest.fixture(autouse=True)
def nothing_set(monkeypatch, tmp_path):
    """No setting in the environment, and a working directory without a file."""
    for name in AppSettings.model_fields:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(tmp_path)


@pytest.fixture
def home_dotenv():
    """The `.env` of the home of the tests, removed after the test that writes it."""
    path = LIONAGI_HOME / ".env"
    if path.exists():
        pytest.skip(f"{path} already exists; this test does not replace a file it did not write")
    LIONAGI_HOME.mkdir(parents=True, exist_ok=True)
    yield path
    path.unlink(missing_ok=True)


# --- where a setting comes from ------------------------------------------------------------------------


def test_without_a_source_a_setting_has_its_default():
    made = AppSettings()
    assert (made.LIONAGI_CHAT_PROVIDER, made.LIONAGI_CHAT_MODEL) == ("openai", "gpt-4.1-mini")
    others = set(AppSettings.model_fields) - {"LIONAGI_CHAT_PROVIDER", MODEL}
    assert {getattr(made, name) for name in others} == {None}


def test_each_source_wins_over_the_one_before_it(home_dotenv, tmp_path, monkeypatch):
    files = [home_dotenv, *(tmp_path / name for name in (".env", ".env.local", ".secrets.env"))]
    assert AppSettings()._dotenv_files == tuple(files)
    for file in files:
        file.write_text(f"{MODEL}={file.name} of {file.parent.name}\n")
        assert AppSettings().LIONAGI_CHAT_MODEL == f"{file.name} of {file.parent.name}"
    monkeypatch.setenv(MODEL, "environment")
    assert AppSettings().LIONAGI_CHAT_MODEL == "environment"
    assert AppSettings(LIONAGI_CHAT_MODEL="given").LIONAGI_CHAT_MODEL == "given"


def test_a_name_is_read_in_any_case_and_an_unknown_one_is_left(monkeypatch):
    monkeypatch.setenv(MODEL.lower(), "mine")
    monkeypatch.setenv("UNKNOWN_SETTING", "x")
    made = AppSettings()
    assert made.LIONAGI_CHAT_MODEL == "mine" and not hasattr(made, "UNKNOWN_SETTING")


def test_the_files_are_those_of_the_directory_the_settings_were_made_in(tmp_path, monkeypatch):
    (tmp_path / ".env").write_text("K=here")
    (tmp_path / "other").mkdir()
    (tmp_path / "other/.env").write_text("K=there")
    made = AppSettings()
    monkeypatch.chdir(tmp_path / "other")
    assert (made.dotenv_value("K"), AppSettings().dotenv_value("K")) == ("here", "there")


def test_the_settings_of_lionagi_are_one_object_that_does_not_change():
    assert AppSettings._instance is settings and isinstance(settings, AppSettings)
    with pytest.raises(ValidationError, match="frozen"):
        settings.LIONAGI_CHAT_MODEL = "other"


# --- a dotenv file -------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "value"),
    [
        ("K=v", "v"),
        ("export K = v  # a comment", "v"),
        ("'K'=v#kept", "v#kept"),
        ("K='a # b\\n'", "a # b\\n"),
        ('K="a\\n\\"b\\"\nc"  # d', 'a\n"b"\nc'),
        ("K=", ""),
        ("K", None),
        ("k=v", "v"),
        ("K=1\nK=2", "2"),
        ("A=x\nK=${A}-${MISSING:-y}-${MISSING}", "x-y-"),
        ("K=${FROM_ENVIRONMENT}", "there"),
        ("K='open\nK=v", "v"),
        ('K="v" more\n', None),
        ("# K=v\n\n=v\n", None),
        ("\u00e9=1\r\nK=\u4e2d\r\n", "\u4e2d"),
    ],
)
def test_what_a_dotenv_file_can_hold(tmp_path, monkeypatch, text, value):
    monkeypatch.setenv("FROM_ENVIRONMENT", "there")
    monkeypatch.delenv("MISSING", raising=False)
    (tmp_path / ".env").write_bytes(text.encode())
    assert AppSettings().dotenv_value("K") == value


def test_a_line_that_is_not_read_is_named_once_without_its_text(tmp_path, caplog):
    file = tmp_path / ".env"
    file.write_text("# a comment\n\nGROQ_API_KEY=\"made.up\nK=v\n\nmade up\n='made.up'\nNAME\n")
    made = AppSettings()
    assert made.GROQ_API_KEY is None and made.dotenv_value("K") == "v"
    assert [record.args for record in caplog.records] == [(file, 3), (file, 6), (file, 7)]
    assert "made" not in caplog.text.replace(str(file), "")


def test_a_name_without_a_value_leaves_the_default(tmp_path):
    (tmp_path / ".env").write_text("LIONAGI_CHAT_PROVIDER\n")
    assert AppSettings().LIONAGI_CHAT_PROVIDER == "openai"


# --- the secrets ---------------------------------------------------------------------------------------


def test_a_secret_is_read_by_its_name_and_not_shown(tmp_path, monkeypatch):
    (tmp_path / ".env").write_text("GROQ_API_KEY=from.a.file")
    monkeypatch.setenv("OPENAI_API_KEY", "from.environment")
    made = AppSettings(ANTHROPIC_API_KEY=SecretStr("as.given"))
    for name, value in (
        ("GROQ_API_KEY", "from.a.file"),
        ("OPENAI_API_KEY", "from.environment"),
        ("ANTHROPIC_API_KEY", "as.given"),
    ):
        assert isinstance(getattr(made, name), SecretStr)
        assert made.get_secret(name) == value and value not in repr(made)


def test_ollama_needs_no_secret():
    for name in ("OLLAMA_API_KEY", "some_ollama_key"):
        assert AppSettings().get_secret(name) == "ollama"
    assert AppSettings(OLLAMA_API_KEY="its.own").get_secret("OLLAMA_API_KEY") == "its.own"


@pytest.mark.parametrize(
    ("name", "error", "why"),
    [
        ("OPENAI_API_KEY", ValueError, "is not set"),
        ("NO_SUCH_KEY", AttributeError, "not found in settings"),
        (MODEL, TypeError, "is not a secret"),
        ("DOTENV_FILES", TypeError, "is not a secret"),
    ],
)
def test_what_is_no_secret_or_not_set_is_refused(name, error, why):
    with pytest.raises(error, match=f"'{name}' {why}"):
        AppSettings().get_secret(name)
