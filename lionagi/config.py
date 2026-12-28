# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

import codecs
import os
import re
from collections.abc import Iterable
from inspect import getattr_static
from pathlib import Path
from typing import Any, ClassVar, get_args

from pydantic import BaseModel, ConfigDict, PrivateAttr, SecretStr

from lionagi._paths import LIONAGI_HOME

_BLANK = re.compile(r"\s*(?:export[^\S\n]+)?")
_KEY = re.compile(r"'([^']+)'|(?!['#])([^=\#\s]+)|(?=\#)")
_EQUALS = re.compile(r"[^\S\n]*(=[^\S\n]*)?")
_QUOTED = {
    "'": (re.compile(r"'((?:\\'|[^'])*)'"), re.compile(r"\\[\\']")),
    '"': (re.compile(r'"((?:\\"|[^"])*)"'), re.compile(r"\\[\\'\"abfnrtv]")),
}
_REST = re.compile(r"[^\n]*")
_END = re.compile(r"(?:[^\S\n]*#[^\n]*)?[^\S\n]*(?:\n|\Z)")
_COMMENT = re.compile(r"\s+#.*")
_REFERENCE = re.compile(r"\$\{([^\}:]*)(?::-([^\}]*))?\}")


def _bindings(text: str) -> Iterable[tuple[str, str | None]]:
    """Each name of a dotenv file with its text, None for a name without `=`. A line that is no binding is skipped."""
    at = 0
    while (at := _BLANK.match(text, at).end()) < len(text):
        name = value = None
        if key := _KEY.match(text, at):
            name = key[1] or key[2]
            equals = _EQUALS.match(text, key.end())
            at = equals.end()
            if equals[1]:
                pattern, escapes = _QUOTED.get(text[at : at + 1], (None, None))
                if pattern is None:
                    rest = _REST.match(text, at)
                    value, at = _COMMENT.sub("", rest[0]).rstrip(), rest.end()
                elif quoted := pattern.match(text, at):
                    value = escapes.sub(lambda m: codecs.decode(m[0], "unicode-escape"), quoted[1])
                    at = quoted.end()
        end = _END.match(text, at) if key else None
        if end and name:
            yield name, value
        at = end.end() if end else _REST.match(text, at).end()


def _read_dotenv(paths: Iterable[Path]) -> dict[str, str | None]:
    """What the files hold, by the name in lower case. A later file wins over an earlier one.

    `${NAME}` and `${NAME:-default}` in a value stand for a name set above it in the file, or else in the environment.
    """
    held: dict[str, str | None] = {}
    for path in paths:
        if not (path.is_file() or path.is_fifo()):
            continue
        known: dict[str, str | None] = {}

        def named(reference: re.Match[str], known: dict[str, str | None] = known) -> str:
            name, default = reference.groups()
            found = known[name] if name in known else os.environ.get(name, default)
            return found or ""

        for name, value in _bindings(path.read_text(encoding="utf-8")):
            known[name] = value and _REFERENCE.sub(named, value)
        held.update((name.lower(), value) for name, value in known.items())
    return held


class AppSettings(BaseModel):
    """lionagi's settings: what is passed, else the environment's, else the dotenv files', else the default.

    A name is read in any case.
    """

    model_config = ConfigDict(frozen=True, extra="ignore")

    # A later file overrides an earlier one and the environment overrides every file, so the
    # user-wide file under LIONAGI_HOME supplies defaults the working directory can replace.
    DOTENV_FILES: ClassVar[tuple[Path, ...]] = (
        LIONAGI_HOME / ".env",
        Path(".env"),
        Path(".env.local"),
        Path(".secrets.env"),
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
        files = tuple(path.expanduser().absolute() for path in self.DOTENV_FILES)
        held = _read_dotenv(files)
        held.update((name.lower(), value) for name, value in os.environ.items())
        found = {name: held.get(name.lower()) for name in type(self).model_fields}
        super().__init__(**{k: v for k, v in found.items() if v is not None} | values)
        self._dotenv_files = files

    def dotenv_value(self, name: str) -> str | None:
        """What the dotenv files hold under `name`, in any case, read now. None when none of them does."""
        return _read_dotenv(self._dotenv_files).get(name.lower())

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
