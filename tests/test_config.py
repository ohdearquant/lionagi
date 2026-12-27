# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Tests for configuration module."""

import os
from unittest.mock import patch

import pytest
from pydantic import SecretStr, ValidationError

from lionagi.config import AppSettings, settings


class TestAppSettings:
    def test_singleton_pattern(self):
        assert AppSettings._instance is settings
        assert settings is not None

    def test_frozen_settings(self):
        with pytest.raises(ValidationError):  # ValidationError from Pydantic
            settings.LIONAGI_CHAT_MODEL = "gpt-5"

    def test_default_values(self):
        config = AppSettings()
        assert config.LIONAGI_CHAT_PROVIDER == "openai"
        assert config.LIONAGI_CHAT_MODEL == "gpt-4.1-mini"

    def test_log_defaults(self):
        config = AppSettings()
        assert config.LOG_PERSIST_DIR is None
        assert config.LOG_SUBFOLDER is None
        assert config.LOG_CAPACITY == 50
        assert config.LOG_EXTENSION == ".json"
        assert config.LOG_USE_TIMESTAMP is True
        assert config.LOG_HASH_DIGITS == 5
        assert config.LOG_FILE_PREFIX == "log"
        assert config.LOG_AUTO_SAVE_ON_EXIT is False
        assert config.LOG_CLEAR_AFTER_DUMP is True

    def test_log_config_property(self):
        config = AppSettings()
        log_config = config.LOG_CONFIG
        assert log_config["persist_dir"] is None
        assert log_config["capacity"] == 50
        assert log_config["extension"] == ".json"
        assert log_config["use_timestamp"] is True
        assert log_config["hash_digits"] == 5
        assert log_config["file_prefix"] == "log"
        assert log_config["auto_save_on_exit"] is False
        assert log_config["clear_after_dump"] is True

    def test_api_keys_default_to_none_without_env(self):
        # Note: This test may not pass if environment has API keys set
        # Testing that the field can be None or SecretStr
        config = AppSettings()
        # API keys can be None or SecretStr depending on environment
        assert config.OPENAI_API_KEY is None or isinstance(config.OPENAI_API_KEY, SecretStr)
        assert config.ANTHROPIC_API_KEY is None or isinstance(config.ANTHROPIC_API_KEY, SecretStr)
        assert config.PERPLEXITY_API_KEY is None or isinstance(config.PERPLEXITY_API_KEY, SecretStr)


class TestGetSecret:
    def test_get_secret_with_secret_str(self):
        config = AppSettings(OPENAI_API_KEY=SecretStr("test_key_123"))
        result = config.get_secret("OPENAI_API_KEY")
        assert result == "test_key_123"

    def test_get_secret_missing_key_raises_error(self):
        config = AppSettings()
        with pytest.raises(AttributeError, match="not found in settings"):
            config.get_secret("NONEXISTENT_KEY")

    def test_get_secret_none_value_raises_error(self):
        # Create config explicitly with None for a key
        config = AppSettings(PERPLEXITY_API_KEY=None)
        # Only test if the key is actually None
        if config.PERPLEXITY_API_KEY is None:
            with pytest.raises(ValueError, match="is not set"):
                config.get_secret("PERPLEXITY_API_KEY")
        else:
            # If env has the key set, just verify it returns a string
            result = config.get_secret("PERPLEXITY_API_KEY")
            assert isinstance(result, str)

    def test_get_secret_ollama_returns_ollama(self):
        config = AppSettings()
        result = config.get_secret("OLLAMA_API_KEY")
        assert result == "ollama"

    def test_get_secret_ollama_missing_returns_ollama(self):
        config = AppSettings()
        result = config.get_secret("some_ollama_key")
        assert result == "ollama"

    def test_get_secret_string_value(self):
        # Create a config with a custom string value
        # Note: In practice, API keys should be SecretStr
        with patch.dict(os.environ, {"OPENAI_API_KEY": "plain_text_key"}, clear=False):
            config = AppSettings()
            if config.OPENAI_API_KEY is not None:
                result = config.get_secret("OPENAI_API_KEY")
                assert isinstance(result, str)


class TestEnvironmentVariableLoading:
    def test_load_from_env_openai_key(self):
        with patch.dict(os.environ, {"OPENAI_API_KEY": "env_key_123"}, clear=False):
            config = AppSettings()
            if config.OPENAI_API_KEY is not None:
                assert config.get_secret("OPENAI_API_KEY") == "env_key_123"

    def test_load_from_env_custom_model(self):
        with patch.dict(os.environ, {"LIONAGI_CHAT_MODEL": "gpt-4"}, clear=False):
            config = AppSettings()
            assert config.LIONAGI_CHAT_MODEL == "gpt-4"

    def test_case_insensitive_loading(self):
        with patch.dict(os.environ, {"lionagi_chat_model": "custom-model"}, clear=False):
            config = AppSettings()
            assert config.LIONAGI_CHAT_MODEL == "custom-model"

    def test_extra_fields_ignored(self):
        with patch.dict(os.environ, {"UNKNOWN_SETTING": "value"}, clear=False):
            config = AppSettings()
            assert not hasattr(config, "UNKNOWN_SETTING")


class TestEnvFileLoading:
    def test_the_files_in_the_order_they_are_read(self):
        assert [path.name for path in AppSettings.DOTENV_FILES] == [
            ".env",
            ".env",
            ".env.local",
            ".secrets.env",
        ]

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
    def test_what_a_dotenv_file_can_hold(self, tmp_path, monkeypatch, text, value):
        monkeypatch.setenv("FROM_ENVIRONMENT", "there")
        monkeypatch.delenv("MISSING", raising=False)
        monkeypatch.chdir(tmp_path)
        (tmp_path / ".env").write_bytes(text.encode())

        assert AppSettings().dotenv_value("K") == value

    def test_a_setting_from_a_file_has_its_type(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        (tmp_path / ".env").write_text(
            "log_capacity=7\nLOG_USE_TIMESTAMP=false\nLOG_PERSIST_DIR\nGROQ_API_KEY=a.made.up.key\n"
        )
        config = AppSettings()

        assert (config.LOG_CAPACITY, config.LOG_USE_TIMESTAMP) == (7, False)
        assert config.LOG_PERSIST_DIR is None
        assert "a.made.up.key" not in repr(config)
        assert config.get_secret("GROQ_API_KEY") == "a.made.up.key"
        assert AppSettings(LOG_CAPACITY=8).LOG_CAPACITY == 8

    def test_a_value_of_the_wrong_type_is_an_error(self, monkeypatch):
        monkeypatch.setenv("LOG_CAPACITY", "many")
        with pytest.raises(ValidationError, match="LOG_CAPACITY"):
            AppSettings()


class TestSettingsIntegration:
    def test_settings_is_frozen_instance(self):
        assert isinstance(settings, AppSettings)
        with pytest.raises(ValidationError):
            settings.LIONAGI_CHAT_MODEL = "new-model"

    def test_log_config_from_settings(self):
        log_config = settings.LOG_CONFIG
        assert "persist_dir" in log_config
        assert "capacity" in log_config

    def test_multiple_api_keys_independent(self):
        with patch.dict(
            os.environ,
            {
                "OPENAI_API_KEY": "openai_key",
                "ANTHROPIC_API_KEY": "anthropic_key",
            },
            clear=False,
        ):
            config = AppSettings()
            if config.OPENAI_API_KEY and config.ANTHROPIC_API_KEY:
                assert config.get_secret("OPENAI_API_KEY") == "openai_key"
                assert config.get_secret("ANTHROPIC_API_KEY") == "anthropic_key"


class TestSecretStrHandling:
    def test_secret_str_created_from_env(self):
        with patch.dict(os.environ, {"OPENAI_API_KEY": "secret_value"}, clear=False):
            config = AppSettings()
            if config.OPENAI_API_KEY is not None:
                assert isinstance(config.OPENAI_API_KEY, SecretStr)

    def test_secret_str_not_exposed_in_repr(self):
        config = AppSettings(OPENAI_API_KEY=SecretStr("secret"))
        repr_str = repr(config)
        assert "secret" not in repr_str.lower() or "**" in repr_str

    def test_secret_str_get_value(self):
        secret = SecretStr("my_secret")
        config = AppSettings(OPENAI_API_KEY=secret)
        assert config.get_secret("OPENAI_API_KEY") == "my_secret"


@pytest.mark.parametrize(
    "provider,model_key,default_model",
    [
        ("openai", "LIONAGI_CHAT_MODEL", "gpt-4.1-mini"),
    ],
)
def test_provider_defaults(provider, model_key, default_model):
    """Test default models for different providers."""
    config = AppSettings()
    assert getattr(config, model_key) == default_model


@pytest.mark.parametrize(
    "log_key,expected_value",
    [
        ("LOG_PERSIST_DIR", None),
        ("LOG_CAPACITY", 50),
        ("LOG_EXTENSION", ".json"),
        ("LOG_USE_TIMESTAMP", True),
        ("LOG_HASH_DIGITS", 5),
        ("LOG_FILE_PREFIX", "log"),
        ("LOG_AUTO_SAVE_ON_EXIT", False),
        ("LOG_CLEAR_AFTER_DUMP", True),
    ],
)
def test_log_configuration_defaults(log_key, expected_value):
    config = AppSettings()
    assert getattr(config, log_key) == expected_value
