# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

import codecs
import logging
import os
import re
from collections.abc import Iterable
from functools import cache
from inspect import getattr_static
from pathlib import Path
from typing import Any, ClassVar, get_args

from pydantic import BaseModel, ConfigDict, PrivateAttr, SecretStr

from lionagi._paths import LIONAGI_HOME

logger = logging.getLogger(__name__)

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


@cache
def _not_read(path: Path, line: int) -> None:
    """Say once that a line is skipped. Its text may be a secret and is not shown."""
    logger.warning(
        "%s, line %d is skipped: it is no NAME=value, or its quote is not closed", path, line
    )


def _bindings(path: Path) -> Iterable[tuple[str, str | None]]:
    """Each name of a dotenv file with its text, None for a name without `=`. A line that is no binding is skipped."""
    text = path.read_text(encoding="utf-8")
    at = 0
    while (at := _BLANK.match(text, at).end()) < len(text):
        start, name, value = at, None, None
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
        if not end:
            _not_read(path, text.count("\n", 0, start) + 1)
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

        for name, value in _bindings(path):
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
    PERPLEXITY_API_KEY: SecretStr | None = None
    GROQ_API_KEY: SecretStr | None = None
    ANTHROPIC_API_KEY: SecretStr | None = None
    NVIDIA_NIM_API_KEY: SecretStr | None = None
    GEMINI_API_KEY: SecretStr | None = None
    DEEPSEEK_API_KEY: SecretStr | None = None

    LIONAGI_CHAT_PROVIDER: str = "openai"
    LIONAGI_CHAT_MODEL: str = "gpt-4.1-mini"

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


settings = AppSettings()
AppSettings._instance = settings
