# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

import os
from inspect import getattr_static
from pathlib import Path
from typing import Any, ClassVar, get_args

from pydantic import PrivateAttr, SecretStr
from pydantic_settings import BaseSettings, DotEnvSettingsSource, SettingsConfigDict

from lionagi._paths import LIONAGI_HOME


class AppSettings(BaseSettings, frozen=True):
    model_config = SettingsConfigDict(
        # A later file overrides an earlier one and the environment overrides every file, so the
        # user-wide file under LIONAGI_HOME supplies defaults the working directory can replace.
        env_file=(LIONAGI_HOME / ".env", ".env", ".env.local", ".secrets.env"),
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    OPENAI_API_KEY: SecretStr | None = None
    OPENROUTER_API_KEY: SecretStr | None = None
    OLLAMA_API_KEY: SecretStr | None = None
    EXA_API_KEY: SecretStr | None = None
    TAVILY_API_KEY: SecretStr | None = None
    FIRECRAWL_API_KEY: SecretStr | None = None
    PERPLEXITY_API_KEY: SecretStr | None = None
    GROQ_API_KEY: SecretStr | None = None
    ANTHROPIC_API_KEY: SecretStr | None = None
    NVIDIA_NIM_API_KEY: SecretStr | None = None
    GEMINI_API_KEY: SecretStr | None = None
    DEEPSEEK_API_KEY: SecretStr | None = None

    LIONAGI_CHAT_PROVIDER: str = "openai"
    LIONAGI_CHAT_MODEL: str = "gpt-4.1-mini"

    # No log directory by default: a Branch keeps its logs in memory. Set one
    # (and LOG_AUTO_SAVE_ON_EXIT) to write them to disk.
    LOG_PERSIST_DIR: str | None = None
    LOG_SUBFOLDER: str | None = None
    LOG_CAPACITY: int = 50
    LOG_EXTENSION: str = ".json"
    LOG_USE_TIMESTAMP: bool = True
    LOG_HASH_DIGITS: int = 5
    LOG_FILE_PREFIX: str = "log"
    LOG_AUTO_SAVE_ON_EXIT: bool = False
    LOG_CLEAR_AFTER_DUMP: bool = True
    # Keep base64 image/audio payloads out of the log files; each entry keeps a
    # placeholder naming the field, media type and byte length. Set false to log
    # payloads verbatim, at the cost of log files as large as the media.
    LOG_REDACT_BINARY: bool = True
    LOG_REDACT_BINARY_THRESHOLD: int = 1024

    _instance: ClassVar[Any] = None
    # The dotenv files this instance was built from, as absolute paths, so a later
    # chdir cannot change which file a credential is read from.
    _dotenv_files: tuple[Path, ...] = PrivateAttr(default=())

    def __init__(self, **values: Any) -> None:
        super().__init__(**values)
        files = values["_env_file"] if "_env_file" in values else self.model_config.get("env_file")
        if files is None:
            files = ()
        elif isinstance(files, str | os.PathLike):
            files = (files,)
        self._dotenv_files = tuple(Path(f).expanduser().absolute() for f in files)

    def dotenv_value(self, name: str) -> str | None:
        """What the dotenv files hold under `name`, in any case, read now. None when none of them does."""
        config = type(self).model_config
        source = DotEnvSettingsSource(
            type(self),
            env_file=self._dotenv_files,
            env_file_encoding=config.get("env_file_encoding"),
            case_sensitive=False,
        )
        return source.env_vars.get(name.lower())

    def get_secret(self, key_name: str) -> str:
        field = type(self).model_fields.get(key_name)
        if field is None:
            try:
                getattr_static(self, key_name)
            except AttributeError:
                if "ollama" in key_name.lower():
                    return "ollama"
                raise AttributeError(f"Secret key '{key_name}' not found in settings") from None
            raise TypeError(f"Setting '{key_name}' is not a secret")
        if field.annotation is not SecretStr and SecretStr not in get_args(field.annotation):
            raise TypeError(f"Setting '{key_name}' is not a secret")

        secret = getattr(self, key_name)
        if secret is None:
            if "ollama" in key_name.lower():
                return "ollama"
            raise ValueError(f"Secret key '{key_name}' is not set")

        if isinstance(secret, SecretStr):
            return secret.get_secret_value()

        return str(secret)

    @property
    def LOG_CONFIG(self) -> dict[str, Any]:
        return {
            "persist_dir": self.LOG_PERSIST_DIR,
            "subfolder": self.LOG_SUBFOLDER,
            "capacity": self.LOG_CAPACITY,
            "extension": self.LOG_EXTENSION,
            "use_timestamp": self.LOG_USE_TIMESTAMP,
            "hash_digits": self.LOG_HASH_DIGITS,
            "file_prefix": self.LOG_FILE_PREFIX,
            "auto_save_on_exit": self.LOG_AUTO_SAVE_ON_EXIT,
            "clear_after_dump": self.LOG_CLEAR_AFTER_DUMP,
            "redact_binary": self.LOG_REDACT_BINARY,
            "redact_binary_threshold": self.LOG_REDACT_BINARY_THRESHOLD,
        }


settings = AppSettings()
AppSettings._instance = settings
