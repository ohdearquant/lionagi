# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import logging
import re
import weakref
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field, PrivateAttr, field_validator

from lionagi.ln import create_path
from lionagi.models.hashable_model import HashableModel
from lionagi.utils import to_dict

from .element import Element
from .pile import Pile, _serialize_records

__all__ = (
    "DataLoggerConfig",
    "LogManagerConfig",
    "Log",
    "DataLogger",
    "LogManager",
    "redact_binary_content",
)

logger = logging.getLogger(__name__)


# A base64 data URI, e.g. "data:image/png;base64,iVBOR..." — the media type is
# optional per RFC 2397 and further parameters may sit between it and ";base64".
_DATA_URI_RE = re.compile(r"^data:([-\w.+]+/[-\w.+]+)?(?:;[-\w.+=]+)*;base64,")

# Bare (not data-URI-wrapped) base64 is only redacted under keys that provider
# schemas use for binary: Anthropic image blocks, Ollama multimodal messages,
# OpenAI image generation, and audio input. Under any other key a base64-shaped
# string is more likely to be an id or a token than an image.
_BINARY_KEYS = frozenset({"data", "b64_json", "image", "images", "audio", "input_audio"})

_BARE_B64_RE = re.compile(r"^[A-Za-z0-9+/]+={0,2}$")


def _b64_decoded_size(payload: str) -> int:
    """Decoded byte length of a base64 string, computed without decoding it."""
    return max(0, len(payload) * 3 // 4 - payload.count("="))


def _placeholder(key: str | None, media_type: str | None, size: int) -> str:
    parts = ["<lionagi:redacted-binary"]
    if key:
        parts.append(f"field={key}")
    if media_type:
        parts.append(f"media_type={media_type}")
    parts.append(f"bytes={size}>")
    return " ".join(parts)


def _redact_str(value: str, key: str | None, media_type: str | None, threshold: int) -> str:
    # Cheap length gate first: nothing under the threshold can be redacted, and
    # this keeps the regexes off the short strings that dominate a payload.
    if len(value) * 3 // 4 < threshold:
        return value

    if match := _DATA_URI_RE.match(value):
        payload = value[match.end() :]
        size = _b64_decoded_size(payload)
        if size >= threshold:
            return _placeholder(key, match.group(1) or media_type, size)
        return value

    # Real base64 is padded to a multiple of 4; requiring that, plus an
    # alphabet with no whitespace or punctuation, keeps prose out.
    if key in _BINARY_KEYS and len(value) % 4 == 0 and _BARE_B64_RE.match(value):
        size = _b64_decoded_size(value)
        if size >= threshold:
            return _placeholder(key, media_type, size)

    return value


def redact_binary_content(
    data: Any,
    *,
    threshold: int = 1024,
    _key: str | None = None,
    _media_type: str | None = None,
) -> Any:
    """Return `data` with base64 binary payloads replaced by placeholders.

    Never mutates its input: subtrees with nothing to redact are returned by
    identity, so the caller's object -- including a payload already queued for a
    provider -- is unchanged.
    """
    if isinstance(data, dict):
        media_type = data.get("media_type") or data.get("mime_type") or _media_type
        out = None
        for k, v in data.items():
            new = redact_binary_content(v, threshold=threshold, _key=k, _media_type=media_type)
            if new is not v:
                if out is None:
                    out = dict(data)
                out[k] = new
        return data if out is None else out

    if isinstance(data, list):
        out = None
        for i, v in enumerate(data):
            new = redact_binary_content(v, threshold=threshold, _key=_key, _media_type=_media_type)
            if new is not v:
                if out is None:
                    out = list(data)
                out[i] = new
        return data if out is None else out

    if isinstance(data, str):
        return _redact_str(data, _key, _media_type, threshold)

    return data


class DataLoggerConfig(BaseModel):
    # No directory by default: the logger keeps entries in memory and writes
    # nothing until a directory (or an explicit dump path) is given.
    persist_dir: str | Path | None = None
    subfolder: str | None = None
    file_prefix: str | None = None
    capacity: int | None = None  # None means unbounded; set a value for long-running sessions
    extension: str = ".json"
    use_timestamp: bool = True
    hash_digits: int | None = Field(5, ge=0, le=10)
    # Saving at collection or interpreter exit is opt-in, and needs persist_dir.
    auto_save_on_exit: bool = False
    clear_after_dump: bool = True
    # Base64 binary (images, audio) is replaced by a placeholder naming the
    # field, media type and byte length. On by default: a vision workload logs
    # its payloads verbatim otherwise, and the bytes are unreadable in a log
    # while being most of its size.
    redact_binary: bool = True
    redact_binary_threshold: int = Field(1024, ge=0)  # decoded bytes

    @field_validator("capacity", "hash_digits", mode="before")
    def _validate_non_negative(cls, value):
        if value is not None:
            if not isinstance(value, int) or value < 0:
                raise ValueError("Capacity and hash_digits must be non-negative.")
        return value

    @field_validator("extension")
    def _ensure_dot_extension(cls, value):
        # Normalize the leading dot first, then validate: an undotted spelling
        # must be held to the same allowlist as its dotted form.
        if not value.startswith("."):
            value = "." + value
        if value not in {".csv", ".json", ".jsonl"}:
            raise ValueError("Extension must be '.csv', '.json' or '.jsonl'.")
        return value


class Log(Element):
    """Immutable log entry wrapping a dict snapshot; mutations raise AttributeError."""

    content: dict[str, Any]
    _immutable: bool = PrivateAttr(False)

    def __setattr__(self, name: str, value: Any) -> None:
        """Raise AttributeError if the log is immutable."""
        if getattr(self, "_immutable", False):
            raise AttributeError("This Log is immutable.")
        super().__setattr__(name, value)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Log:
        """Deserialize a dict from to_dict() into an immutable Log."""
        self = cls.model_validate(data)
        self._immutable = True
        return self

    @classmethod
    def create(cls, content: Element | dict) -> Log:
        """Create a mutable Log from an Element or dict; marks immutable on from_dict only."""
        if isinstance(content, Element | HashableModel):
            content = content.to_dict(mode="json")
        else:
            content = to_dict(content, recursive=True, suppress=True)

        if content == {}:
            logger.warning(
                "No content to log, or original data was of invalid type. Making an empty log..."
            )
            return cls(content={"error": "No content to log."})

        return cls(content=content)


class _PendingLogs:
    """Automatic-save state independent of its logger."""

    def __init__(self, logs: Pile, config: DataLoggerConfig) -> None:
        self.logs = logs
        self.config = config


def _path_for_config(config: DataLoggerConfig) -> Path:
    if config.persist_dir is None:
        raise ValueError(
            "This logger has no directory: pass persist_path= to dump(), "
            "or set persist_dir in its config."
        )
    path_str = str(config.persist_dir)
    if config.subfolder:
        path_str = f"{path_str}/{config.subfolder}"
    return create_path(
        directory=path_str,
        filename=config.file_prefix or "",
        extension=config.extension,
        timestamp=config.use_timestamp,
        random_hash_digits=config.hash_digits,
    )


def _flush_pending(state: _PendingLogs) -> None:
    """Save a snapshot without clearing entries if serialization or writing fails."""
    pile = state.logs
    config = state.config
    if config.persist_dir is None:
        return
    count = 0
    path: str | Path = config.persist_dir
    try:
        with pile._lock:
            count = len(pile.progression)
            if not count:
                return
            entries = {uid: pile.collections[uid] for uid in pile.progression}
            records = pile._ordered_records()

        path = _path_for_config(config)
        suffix = path.suffix.lower()
        if suffix not in (".csv", ".json", ".jsonl"):
            raise ValueError(f"Unsupported file extension: {suffix}")
        text = _serialize_records(records, "csv" if suffix == ".csv" else "json")
        with open(path, "w", encoding="utf-8", newline="") as file:
            if file.write(text) != len(text):
                raise OSError("Incomplete log write")

        if config.clear_after_dump:
            with pile._lock:
                written_ids = [
                    uid for uid, entry in entries.items() if pile.collections.get(uid) is entry
                ]
                pile.progression.exclude(written_ids)
                for uid in written_ids:
                    pile.collections.pop(uid, None)
    except Exception:
        logger.warning("Failed to save %d pending log entries to %s", count, path)


class DataLogger:
    """Log collection with optional auto-dump at capacity, collection, or exit.

    Nothing is written unless a directory is configured (``persist_dir``) or a
    path is passed to ``dump``. Without a directory, ``capacity`` bounds memory
    by dropping the oldest entries. Saving at collection or exit also needs
    ``auto_save_on_exit=True``.

    Log content that refers back to this logger, directly or through another
    object such as a branch, can keep the logger alive until process exit.
    """

    def __init__(
        self,
        *,
        logs: Any = None,
        _config: DataLoggerConfig = None,
        **kwargs,
    ):
        if _config is None:
            _config = DataLoggerConfig(**kwargs)

        if isinstance(logs, dict):
            pile = Pile.from_dict(logs)
        else:
            pile = Pile(collections=logs, item_type=Log, strict_type=True)
        self._pending = _PendingLogs(pile, _config)
        self._left_by_dump = 0

        if _config.auto_save_on_exit and _config.persist_dir is not None:
            # Payloads that refer back to this logger may still retain it until exit.
            weakref.finalize(self, _flush_pending, self._pending)

    @property
    def logs(self) -> Pile:
        return self._pending.logs

    @logs.setter
    def logs(self, value: Pile) -> None:
        self._pending.logs = value

    @property
    def _config(self) -> DataLoggerConfig:
        return self._pending.config

    @_config.setter
    def _config(self, value: DataLoggerConfig) -> None:
        self._pending.config = value

    def log(self, log_: Any) -> None:
        """Add a log entry; at capacity, dumps to file or drops the oldest entries.

        Entries a dump leaves in memory, because ``clear_after_dump`` is off or
        the dump failed, do not count towards the next one: it comes after
        ``capacity`` more entries.
        """
        log_ = Log.create(log_) if not isinstance(log_, Log) else log_
        log_ = self._redact(log_)
        capacity = self._config.capacity
        self._left_by_dump = min(self._left_by_dump, len(self.logs))
        if capacity and len(self.logs) >= capacity:
            if self._config.persist_dir is None:
                # No directory to dump to: keep the newest entries in memory.
                with self.logs._lock:
                    overflow = len(self.logs) - capacity + 1
                    if overflow > 0:
                        self.logs.exclude(list(self.logs.progression)[:overflow])
            elif len(self.logs) - self._left_by_dump >= capacity:
                try:
                    self.dump(clear=self._config.clear_after_dump)
                except Exception as e:
                    logger.error(f"Failed to auto-dump logs: {e}")
                self._left_by_dump = len(self.logs)
        self.logs.include(log_)

    def _redact(self, log_: Log) -> Log:
        """Swap binary payloads for placeholders on the way into the store.

        Works on the Log's own snapshot dict, never on the object that was
        logged -- an APICalling's payload is still queued for the provider when
        this runs, and rewriting it would change the request.
        """
        if not self._config.redact_binary:
            return log_
        content = redact_binary_content(
            log_.content, threshold=self._config.redact_binary_threshold
        )
        if content is log_.content:
            return log_
        return Log.from_dict({**log_.to_dict(), "content": content})

    async def alog(self, log_: Any) -> None:
        """Async variant of log(); auto-dumps to file if capacity is reached."""
        async with self.logs:
            self.log(log_)

    def dump(
        self,
        clear: bool | None = None,
        persist_path: str | Path | None = None,
    ) -> None:
        """Write logs to CSV or JSON; clears afterward if configured."""
        if not self.logs:
            logger.debug("No logs to dump.")
            return

        fp = Path(persist_path or self._create_path())
        suffix = fp.suffix.lower()
        try:
            if suffix == ".csv":
                self.logs.dump(fp, "csv")
            elif suffix in (".json", ".jsonl"):
                self.logs.dump(fp, "json")
            else:
                raise ValueError(f"Unsupported file extension: {suffix}")

            logger.info(f"Dumped logs to {fp}")
            do_clear = self._config.clear_after_dump if clear is None else clear
            if do_clear:
                self.logs.clear()
        except Exception as e:
            # A value of a type JSON does not have is told, not raised. Nothing was written, so every log stays.
            if "JSON serializable" in str(e):
                logger.warning(f"No logs were written to {fp}, and all are kept: {e}")
            else:
                logger.error(f"Failed to dump logs: {e}")
                raise

    async def adump(
        self,
        clear: bool | None = None,
        persist_path: str | Path | None = None,
    ) -> None:
        """Async dump: snapshot under lock, write outside lock, clear only on success."""
        from lionagi.ln.concurrency import run_sync

        async with self.logs:
            if not self.logs:
                logger.debug("No logs to dump.")
                return
            fp = Path(persist_path or self._create_path())
            suffix = fp.suffix.lower()
            if suffix not in (".csv", ".json", ".jsonl"):
                raise ValueError(f"Unsupported file extension: {suffix}")
            snapshot = [self.logs.collections[uid] for uid in self.logs.progression]

        do_clear = self._config.clear_after_dump if clear is None else clear
        obj_key = "csv" if suffix == ".csv" else "json"

        def _write() -> None:
            text = _serialize_records(records, obj_key)
            with open(fp, "w", encoding="utf-8", newline="") as f:
                f.write(text)

        try:
            records = [log_.to_dict(mode="json") for log_ in snapshot]
            await run_sync(_write)
            logger.info(f"Dumped logs to {fp}")
        except Exception as e:
            if "JSON serializable" in str(e):
                logger.warning(f"No logs were written to {fp}, and all are kept: {e}")
            else:
                logger.error(f"Failed to dump logs: {e}")
                raise
            return

        if do_clear:
            async with self.logs:
                written_ids = [log_.id for log_ in snapshot]
                self.logs.progression.exclude(written_ids)
                for uid in written_ids:
                    self.logs.collections.pop(uid, None)

    def _create_path(self) -> Path:
        """Build an output file path from the logger config."""
        return _path_for_config(self._config)

    def save_at_exit(self) -> None:
        """Dump logs on program exit; does nothing when no directory is configured."""
        _flush_pending(self._pending)

    @classmethod
    def from_config(cls, config: DataLoggerConfig, logs: Any = None) -> DataLogger:
        """Construct a DataLogger from a DataLoggerConfig."""
        return cls(_config=config, logs=logs)


LogManagerConfig = DataLoggerConfig
LogManager = DataLogger

# File: lionagi/protocols/generic/log.py
