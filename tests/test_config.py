# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""The settings: where each is read from and which source wins, what a dotenv file can hold, and the secrets."""

import pytest
from pydantic import SecretStr, ValidationError

from lionagi._errors import ConfigurationError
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


def test_a_name_is_read_in_any_case_and_an_unknown_one_is_refused_when_given(monkeypatch):
    monkeypatch.setenv(MODEL.lower(), "mine")
    monkeypatch.setenv("UNKNOWN_SETTING", "x")
    made = AppSettings()
    assert made.LIONAGI_CHAT_MODEL == "mine" and not hasattr(made, "UNKNOWN_SETTING")
    with pytest.raises(ValidationError, match="UNKNOWN_SETTING"):
        AppSettings(UNKNOWN_SETTING="x")


def test_the_files_are_those_of_the_directory_the_settings_were_made_in(tmp_path, monkeypatch):
    (tmp_path / ".env").write_text("K=here")
    (tmp_path / "other").mkdir()
    (tmp_path / "other/.env").write_text("K=there")
    made = AppSettings()
    monkeypatch.chdir(tmp_path / "other")
    assert (made.dotenv_value("K"), AppSettings().dotenv_value("K")) == ("here", "there")


def test_the_settings_of_lionagi_do_not_change():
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


def test_a_byte_order_mark_is_no_part_of_the_first_name(tmp_path):
    (tmp_path / ".env").write_text(f"{MODEL}=mine\n", encoding="utf-8-sig")
    assert AppSettings().LIONAGI_CHAT_MODEL == "mine"


@pytest.mark.parametrize("end", ["\n", "\r\n", "\r"])
@pytest.mark.parametrize(("encoding", "line"), [("utf-16", 1), ("latin-1", 2)])
def test_a_file_that_is_not_utf_8_is_named_without_its_text(tmp_path, encoding, line, end):
    (tmp_path / ".env").write_bytes(f"GROQ_API_KEY=made.up{end}K=\u00e9{end}".encode(encoding))
    with pytest.raises(ConfigurationError) as caught:
        AppSettings()
    assert f"{tmp_path / '.env'}, line {line} is not UTF-8" in str(caught.value)
    # the error of the codec holds the bytes of the file
    assert caught.value.__context__ is None


def test_a_name_without_a_value_leaves_the_default(tmp_path):
    (tmp_path / ".env").write_text("LIONAGI_CHAT_PROVIDER\n")
    assert AppSettings().LIONAGI_CHAT_PROVIDER == "openai"


# --- the secrets ---------------------------------------------------------------------------------------


def test_a_secret_is_not_shown(tmp_path, monkeypatch):
    (tmp_path / ".env").write_text("GROQ_API_KEY=from.a.file")
    monkeypatch.setenv("OPENAI_API_KEY", "from.environment")
    made = AppSettings(ANTHROPIC_API_KEY=SecretStr("as.given"))
    for secret, value in (
        (made.GROQ_API_KEY, "from.a.file"),
        (made.OPENAI_API_KEY, "from.environment"),
        (made.ANTHROPIC_API_KEY, "as.given"),
    ):
        assert secret.get_secret_value() == value and value not in repr(made)
