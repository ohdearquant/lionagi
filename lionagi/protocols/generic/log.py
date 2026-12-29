# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import csv
import io
import json
import logging
import re
import threading
import weakref
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any
from uuid import UUID

from pydantic import BaseModel, Field, PrivateAttr, field_validator

from lionagi.ln import create_path, to_dict
from lionagi.ln.concurrency import Lock as ConcurrencyLock

from .element import ID, Element

__all__ = (
    "DataLoggerConfig",
    "Log",
    "DataLogger",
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
        if isinstance(content, Element):
            content = content.to_dict(mode="json")
        else:
            content = to_dict(content, recursive=True, suppress=True)

        if content == {}:
            logger.warning(
                "No content to log, or original data was of invalid type. Making an empty log..."
            )
            return cls(content={"error": "No content to log."})

        return cls(content=content)


def _serialize_records(records: list[dict], obj_key: str) -> str:
    """Serialize row dicts to a JSONL or CSV string, stdlib-only (no pandas).

    Values come from ``to_dict(mode="json")``; text is value-equal and
    round-trippable via ``Element.from_dict`` but not byte-identical to
    pandas for datetime/high-precision-float fields.
    """
    if obj_key == "json":
        return "".join(
            json.dumps(r, ensure_ascii=False, separators=(",", ":")) + "\n" for r in records
        )
    if obj_key == "csv":
        fieldnames: list[str] = []
        seen: set[str] = set()
        for r in records:
            for key in r:
                if key not in seen:
                    seen.add(key)
                    fieldnames.append(key)
        buf = io.StringIO()
        writer = csv.DictWriter(buf, fieldnames=fieldnames, lineterminator="\n")
        writer.writeheader()
        writer.writerows(records)
        return buf.getvalue()
    raise ValueError(f"Unsupported obj_key: {obj_key}. Supported keys are 'json' and 'csv'.")


def _read_logs(value: Any) -> dict[UUID, Log]:
    """The logs by id, in order, from what a logger was given or saved with: Logs or their dicts in order,
    or the saved form `{"collections": [...], "progression": {"order": [...]}}`, which lionagi 1.x wrote too."""
    order = None
    if value is None:
        items: list = []
    elif isinstance(value, Mapping):
        items = list(value.get("collections") or ())
        order = value.get("order")
        if order is None and isinstance(progression := value.get("progression"), Mapping):
            order = progression.get("order")
    elif isinstance(value, Log):
        items = [value]
    elif isinstance(value, str | bytes) or not isinstance(value, Iterable):
        raise TypeError(f"Logs, or their saved form, not {type(value).__name__}")
    else:
        items = list(value)
    made: list[Log] = []
    for item in items:
        if isinstance(item, Mapping):
            item = dict(item)
            if "node_metadata" in item:  # as `to_dict(mode="db")` writes it
                item["metadata"] = item.pop("node_metadata")
            item = Log.from_dict(item)
        if not isinstance(item, Log):
            raise TypeError(f"a logger holds Logs, not {type(item).__name__}")
        made.append(item)
    by_id = {log_.id: log_ for log_ in made}
    if len(by_id) != len(made):
        raise ValueError("two saved Logs have one id")
    if order is not None:
        ids = [ID.get_id(uid) for uid in order]
        if len(set(ids)) != len(ids) or set(ids) != set(by_id):
            raise ValueError("the saved order does not name the saved Logs, each once")
        by_id = {uid: by_id[uid] for uid in ids}
    return by_id


class _PendingLogs:
    """Automatic-save state independent of its logger: the logs by id, in the order they came, and the
    lock every change to them takes."""

    def __init__(self, logs: dict[UUID, Log], config: DataLoggerConfig) -> None:
        self.logs = logs
        self.config = config
        self.lock = threading.RLock()

    def records(self) -> list[dict]:
        return [log_.to_dict(mode="json") for log_ in self.logs.values()]

    def drop(self, written: dict[UUID, Log]) -> None:
        """Removes the logs that were written, unless one was replaced meanwhile."""
        with self.lock:
            for uid, entry in written.items():
                if self.logs.get(uid) is entry:
                    del self.logs[uid]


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
    config = state.config
    if config.persist_dir is None:
        return
    count = 0
    path: str | Path = config.persist_dir
    try:
        with state.lock:
            count = len(state.logs)
            if not count:
                return
            entries = dict(state.logs)
            records = state.records()

        path = _path_for_config(config)
        suffix = path.suffix.lower()
        if suffix not in (".csv", ".json", ".jsonl"):
            raise ValueError(f"Unsupported file extension: {suffix}")
        text = _serialize_records(records, "csv" if suffix == ".csv" else "json")
        with open(path, "w", encoding="utf-8", newline="") as file:
            if file.write(text) != len(text):
                raise OSError("Incomplete log write")

        if config.clear_after_dump:
            state.drop(entries)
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

        self._pending = _PendingLogs(_read_logs(logs), _config)
        self._async_lock = ConcurrencyLock()
        self._left_by_dump = 0

        if _config.auto_save_on_exit and _config.persist_dir is not None:
            # Payloads that refer back to this logger may still retain it until exit.
            weakref.finalize(self, _flush_pending, self._pending)

    @property
    def logs(self) -> tuple[Log, ...]:
        """The logs in the order they came.

        The read takes no lock and relies on the GIL, so a free-threaded build of Python is not
        supported here.
        """
        return tuple(self._pending.logs.values())

    @logs.setter
    def logs(self, value: Any) -> None:
        read = _read_logs(value)
        with self._pending.lock:
            self._pending.logs = read

    def __len__(self) -> int:
        return len(self._pending.logs)

    def clear(self) -> None:
        """Removes every log."""
        with self._pending.lock:
            self._pending.logs.clear()

    def to_dict(self, mode: str = "python") -> dict[str, Any]:
        """The logs as data, in the saved form `DataLogger(logs=...)` reads back."""
        with self._pending.lock:
            logs = list(self._pending.logs.values())
        return {
            "collections": [log_.to_dict(mode=mode) for log_ in logs],
            "progression": {"order": [str(log_.id) for log_ in logs]},
        }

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
        pending = self._pending
        self._left_by_dump = min(self._left_by_dump, len(pending.logs))
        if capacity and len(pending.logs) >= capacity:
            if self._config.persist_dir is None:
                # No directory to dump to: keep the newest entries in memory.
                with pending.lock:
                    overflow = len(pending.logs) - capacity + 1
                    for uid in list(pending.logs)[: max(overflow, 0)]:
                        del pending.logs[uid]
            elif len(pending.logs) - self._left_by_dump >= capacity:
                try:
                    self.dump(clear=self._config.clear_after_dump)
                except Exception as e:
                    logger.error(f"Failed to auto-dump logs: {e}")
                self._left_by_dump = len(pending.logs)
        with pending.lock:
            pending.logs[log_.id] = log_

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
        async with self._async_lock:
            self.log(log_)

    def dump(
        self,
        clear: bool | None = None,
        persist_path: str | Path | None = None,
    ) -> None:
        """Write logs to CSV or JSON; clears afterward if configured."""
        pending = self._pending
        if not pending.logs:
            logger.debug("No logs to dump.")
            return

        fp = Path(persist_path or self._create_path())
        suffix = fp.suffix.lower()
        try:
            if suffix not in (".csv", ".json", ".jsonl"):
                raise ValueError(f"Unsupported file extension: {suffix}")
            with pending.lock:
                written = dict(pending.logs)
                records = pending.records()
            text = _serialize_records(records, "csv" if suffix == ".csv" else "json")
            with open(fp, "w", encoding="utf-8", newline="") as f:
                f.write(text)

            logger.info(f"Dumped logs to {fp}")
            do_clear = self._config.clear_after_dump if clear is None else clear
            if do_clear:
                pending.drop(written)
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

        pending = self._pending
        async with self._async_lock:
            if not pending.logs:
                logger.debug("No logs to dump.")
                return
            fp = Path(persist_path or self._create_path())
            suffix = fp.suffix.lower()
            if suffix not in (".csv", ".json", ".jsonl"):
                raise ValueError(f"Unsupported file extension: {suffix}")
            with pending.lock:
                written = dict(pending.logs)

        do_clear = self._config.clear_after_dump if clear is None else clear
        obj_key = "csv" if suffix == ".csv" else "json"

        def _write() -> None:
            text = _serialize_records(records, obj_key)
            with open(fp, "w", encoding="utf-8", newline="") as f:
                f.write(text)

        try:
            records = [log_.to_dict(mode="json") for log_ in written.values()]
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
            async with self._async_lock:
                pending.drop(written)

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


# File: lionagi/protocols/generic/log.py
