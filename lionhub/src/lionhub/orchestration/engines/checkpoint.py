# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Stage checkpoints for the review and coding engines (ADR-0034 Amendment 5).

A checkpoint is a versioned JSON file. It names the engine kind, a digest of the run's
input and of the settings that shape stage output, and each completed stage unit with its
events. A run handed a checkpoint path writes the file when it finds none and resumes from
it when it finds one. One run at a time holds a checkpoint: a sibling ``<checkpoint>.lock``
carries an exclusive, non-blocking lock for as long as the run has the checkpoint open.
A checkpoint made from the builder of that input reads it again before each save, and
saves nothing more once it differs from what the digest was taken over.
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import os
import stat
import tempfile
from collections.abc import Callable, Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ValidationError

try:
    import fcntl as _fcntl
except ImportError:  # pragma: no cover - Windows
    _fcntl = None

__all__ = (
    "CHECKPOINT_VERSION",
    "CheckpointError",
    "StageCheckpoint",
    "check_inputs",
    "input_digest",
    "path_digest",
    "record_unit",
    "workspace_moves",
)

CHECKPOINT_VERSION = 1

_ABSENT = "absent"
_UNREADABLE = "unreadable"


class CheckpointError(RuntimeError):
    """A checkpoint this run cannot use; the message names the file and the reason."""


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def input_digest(payload: Mapping[str, Any]) -> str:
    """SHA-256 over the canonical JSON of *payload*, the input and the settings stage output depends on."""
    return hashlib.sha256(_canonical(payload).encode("utf-8")).hexdigest()


def _changed_keys(before: Mapping[str, Any], after: Mapping[str, Any]) -> list[str]:
    return [
        key
        for key in sorted(set(before) | set(after))
        if key not in before
        or key not in after
        or _canonical(before[key]) != _canonical(after[key])
    ]


def _changed_inputs(before: Mapping[str, Any], after: Mapping[str, Any]) -> list[str]:
    """The inputs that differ, as ``key``, or as ``key.subkey`` inside a mapping on both sides."""
    names: list[str] = []
    for key in _changed_keys(before, after):
        old, new = before.get(key), after.get(key)
        if isinstance(old, Mapping) and isinstance(new, Mapping):
            names.extend(f"{key}.{sub}" for sub in _changed_keys(old, new))
        else:
            names.append(key)
    return names


def path_digest(path: Path) -> str:
    """The state of one workspace path, compared as a string.

    ``absent`` for a path that does not exist; a link's target rather than what it points
    at, so a link that is repointed counts as changed; ``dir`` for a directory; otherwise the
    SHA-256 of the file's bytes. A path that exists but cannot be read is ``unreadable``,
    which :func:`workspace_moves` never treats as unchanged.
    """
    try:
        st = path.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return _ABSENT
    except OSError:
        return _UNREADABLE
    try:
        if stat.S_ISLNK(st.st_mode):
            target = os.fsencode(os.readlink(path))
            return "link:" + hashlib.sha256(target).hexdigest()
        if stat.S_ISDIR(st.st_mode):
            return "dir"
        if not stat.S_ISREG(st.st_mode):
            # A device, socket or pipe is compared by its kind; reading one could block.
            return f"special:{stat.S_IFMT(st.st_mode):o}"
        digest = hashlib.sha256()
        with open(path, "rb") as fh:
            for block in iter(lambda: fh.read(1 << 20), b""):
                digest.update(block)
    except OSError:
        return _UNREADABLE
    return "sha256:" + digest.hexdigest()


def workspace_moves(recorded: Mapping[str, Any], current: Mapping[str, Any]) -> list[str]:
    """Paths whose state differs between a unit's recorded workspace and the current one.

    Both mappings carry ``paths`` (path to :func:`path_digest`); *current* also carries
    ``listed``, the paths ``git status --porcelain`` lists now. A recorded path moved when
    its current state differs, so a path recorded absent must still be absent and a path
    deleted since counts as changed. A listed path the record does not name moved too: it
    was clean when the unit completed and is not now. A path that could not be read when the
    unit completed always counts as moved.
    """
    recorded_paths = recorded.get("paths") or {}
    current_paths = current.get("paths") or {}
    moved = {
        path
        for path, state in recorded_paths.items()
        if state == _UNREADABLE or current_paths.get(path) != state
    }
    moved.update(path for path in current.get("listed") or () if path not in recorded_paths)
    return sorted(moved)


class StageCheckpoint:
    """One run's hold on a checkpoint file: its lock, the units it found and the units it adds.

    :meth:`open` takes the lock and reads the file, refusing one this run cannot resume
    from. A missing file is written at once with no units, so a path that cannot be written
    fails before any agent is made. :meth:`record` adds or replaces a unit and rewrites the
    file atomically. Once :meth:`close` has released the lock nothing more is written, so a
    stage that finishes after its run let the checkpoint go cannot interleave with the next
    holder's units.

    The input digest is given either as *digest* or as *inputs*, a callable returning the
    payload :func:`input_digest` is taken over. A checkpoint given *inputs* reads them again
    at each :meth:`check`, which :meth:`record` runs first, so a setting the run changed
    after the checkpoint was made stops the saves instead of being saved under a digest
    that does not describe it.
    """

    def __init__(
        self,
        path: str | os.PathLike[str],
        *,
        engine: str,
        digest: str | None = None,
        inputs: Callable[[], Mapping[str, Any]] | None = None,
        event_types: Iterable[type[BaseModel]],
    ) -> None:
        self.path = Path(path).expanduser()
        self.lock_path = self.path.with_name(self.path.name + ".lock")
        self.engine = engine
        self._inputs = inputs
        self._opened_inputs = ""
        self._inputs_changed: str | None = None
        if inputs is not None and digest is None:
            self._opened_inputs = _canonical(inputs())
            self.digest = hashlib.sha256(self._opened_inputs.encode("utf-8")).hexdigest()
        elif inputs is None and digest is not None:
            self.digest = digest
        else:
            raise TypeError("StageCheckpoint takes exactly one of digest and inputs")
        self._types = {cls.__name__: cls for cls in event_types}
        self._units: dict[str, dict[str, Any]] = {}
        self._lock_fd: int | None = None

    @property
    def temp_affixes(self) -> tuple[str, str]:
        """The prefix and suffix of the temporary file a rewrite goes through.

        The file sits beside the checkpoint and is named ``.<name>.<random>.tmp``, where
        ``<random>`` is not empty and holds no ``/``. A hard kill between its creation and its
        rename can leave it behind.
        """
        return f".{self.path.name}.", ".tmp"

    # -- lifecycle ------------------------------------------------------------

    def open(self) -> StageCheckpoint:
        """Take the lock and load the file; raise :class:`CheckpointError` naming the reason."""
        self._take_lock()
        try:
            self._load()
        except BaseException:
            self.close()
            raise
        return self

    def close(self) -> None:
        """Release the lock; later :meth:`record` calls write nothing. Safe to call twice."""
        fd, self._lock_fd = self._lock_fd, None
        if fd is None:
            return
        try:
            if _fcntl is not None:
                _fcntl.flock(fd, _fcntl.LOCK_UN)
            else:  # pragma: no cover - Windows
                import msvcrt

                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        finally:
            os.close(fd)

    def __enter__(self) -> StageCheckpoint:
        return self.open()

    def __exit__(self, *exc: object) -> None:
        self.close()

    # -- reading ----------------------------------------------------------------

    def units(self) -> list[str]:
        """The completed units, in the order they were written."""
        return list(self._units)

    def has(self, unit: str) -> bool:
        return unit in self._units

    def events(self, unit: str) -> list[BaseModel]:
        """Fresh instances of the events *unit* saved, so the run may change them freely."""
        return [self._event(entry) for entry in self._units[unit]["events"]]

    def state(self, unit: str) -> dict[str, Any] | None:
        """What *unit* recorded beside its events (for coding, the workspace), or None."""
        state = self._units[unit].get("state")
        return dict(state) if isinstance(state, dict) else None

    @property
    def inputs_changed(self) -> str | None:
        """Why the checkpoint saves no further unit, once :meth:`check` has seen a change."""
        return self._inputs_changed

    def check(self) -> None:
        """Raise :class:`CheckpointError` once an input differs from when the digest was taken.

        Only a checkpoint given *inputs* is checked, and only while it is open. The error
        names each input that changed. Once a change is seen, every later check raises the
        same error, even after the setting is put back: a unit that finished in between may
        have run under the changed setting.
        """
        if self._inputs is None or self._lock_fd is None:
            return
        if self._inputs_changed is None:
            now = _canonical(self._inputs())
            if now == self._opened_inputs:
                return
            names = ", ".join(_changed_inputs(json.loads(self._opened_inputs), json.loads(now)))
            self._inputs_changed = f"saves no further unit: {names} changed after the run opened it"
        raise self._refuse(self._inputs_changed)

    # -- writing ----------------------------------------------------------------

    def record(
        self,
        unit: str,
        events: Sequence[BaseModel],
        *,
        state: Mapping[str, Any] | None = None,
    ) -> None:
        """Add or replace *unit* and rewrite the file; nothing is written once closed.

        Raises :class:`CheckpointError` when :meth:`check` does.
        """
        if self._lock_fd is None:
            return
        self.check()
        entry: dict[str, Any] = {
            "events": [
                {"type": type(event).__name__, "data": event.model_dump(mode="json")}
                for event in events
            ]
        }
        if state is not None:
            entry["state"] = dict(state)
        self._units.pop(unit, None)
        self._units[unit] = entry
        self._write()

    def discard(self, units: Iterable[str]) -> None:
        """Drop *units* this run will not reuse, so a later resume does not meet them either."""
        dropped = [unit for unit in units if self._units.pop(unit, None) is not None]
        if dropped and self._lock_fd is not None:
            self._write()

    def remove(self) -> None:
        """Delete the file and forget its units, so no later run resumes from them.

        For a unit that must be dropped when the file cannot be rewritten: removing the
        file needs no new space. Raises :class:`CheckpointError` naming the file when it
        cannot be removed either. Once the lock is released nothing is removed.
        """
        self._units = {}
        if self._lock_fd is None:
            return
        try:
            self.path.unlink(missing_ok=True)
        except OSError as exc:
            raise self._refuse(
                "holds a unit this run could not drop and cannot be removed: "
                f"{exc.strerror or type(exc).__name__}; remove it before a resume"
            ) from exc

    # -- internals --------------------------------------------------------------

    def _refuse(self, reason: str) -> CheckpointError:
        return CheckpointError(f"checkpoint {self.path} {reason}")

    def _take_lock(self) -> None:
        try:
            # A link planted at the lock path is refused, never followed.
            flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(self.lock_path, flags, 0o600)
        except OSError as exc:
            raise self._refuse(
                f"cannot be locked: {self.lock_path}: {exc.strerror or type(exc).__name__}"
            ) from exc
        try:
            if _fcntl is not None:
                _fcntl.flock(fd, _fcntl.LOCK_EX | _fcntl.LOCK_NB)
            else:  # pragma: no cover - Windows
                import msvcrt

                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            os.close(fd)
            if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EACCES):
                raise self._refuse(
                    f"is held by another run: its lock {self.lock_path} is taken"
                ) from None
            raise self._refuse(
                f"cannot be locked: {self.lock_path}: {exc.strerror or type(exc).__name__}"
            ) from exc
        self._lock_fd = fd

    def _load(self) -> None:
        try:
            raw = self.path.read_bytes()
        except FileNotFoundError:
            self._write()
            return
        except OSError as exc:
            raise self._refuse(f"is not readable: {exc.strerror or type(exc).__name__}") from exc
        try:
            doc = json.loads(raw)
        except ValueError as exc:
            raise self._refuse("is not readable JSON") from exc
        if not isinstance(doc, dict) or not isinstance(doc.get("units"), list):
            raise self._refuse("is not a stage checkpoint")
        version = doc.get("version")
        if version != CHECKPOINT_VERSION:
            raise self._refuse(
                f"has version {version!r}; this version of lionagi reads version "
                f"{CHECKPOINT_VERSION}"
            )
        if doc.get("engine") != self.engine:
            raise self._refuse(
                f"was written by the {doc.get('engine')!r} engine, not the {self.engine!r} engine"
            )
        if doc.get("input_digest") != self.digest:
            raise self._refuse("was written for a different input or different stage settings")
        units: dict[str, dict[str, Any]] = {}
        for entry in doc["units"]:
            if (
                not isinstance(entry, dict)
                or not isinstance(entry.get("unit"), str)
                or not isinstance(entry.get("events"), list)
                or entry["unit"] in units
                or ("state" in entry and not isinstance(entry["state"], dict))
            ):
                raise self._refuse("is not a stage checkpoint")
            for event in entry["events"]:
                self._event(event)
            units[entry["unit"]] = {
                key: value for key, value in entry.items() if key in ("events", "state")
            }
        self._units = units

    def _event(self, entry: Any) -> BaseModel:
        if not isinstance(entry, dict) or not isinstance(entry.get("type"), str):
            raise self._refuse("is not a stage checkpoint")
        cls = self._types.get(entry["type"])
        if cls is None:
            raise self._refuse(
                f"names event type {entry['type']!r}, which the {self.engine} engine does not emit"
            )
        try:
            return cls.model_validate(entry.get("data") or {})
        except ValidationError as exc:
            raise self._refuse(f"holds a {entry['type']} event that does not validate") from exc

    def _write(self) -> None:
        doc = {
            "version": CHECKPOINT_VERSION,
            "engine": self.engine,
            "input_digest": self.digest,
            "units": [{"unit": name, **entry} for name, entry in self._units.items()],
        }
        data = json.dumps(doc, indent=1).encode("utf-8")
        prefix, suffix = self.temp_affixes
        try:
            fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=prefix, suffix=suffix)
        except OSError as exc:
            raise self._refuse(f"cannot be written: {exc.strerror or type(exc).__name__}") from exc
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self.path)
        except BaseException as exc:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            if isinstance(exc, OSError):
                raise self._refuse(
                    f"cannot be written: {exc.strerror or type(exc).__name__}"
                ) from exc
            raise


def check_inputs(run: Any) -> bool:
    """Say whether the inputs of the run's checkpoint still hold, reporting the first change.

    True for a run with no checkpoint. The first change seen is reported on the run as a
    ``checkpoint_inputs_changed`` notice naming what changed; the run goes on, and its
    checkpoint saves no further unit.
    """
    store = getattr(run, "_checkpoint", None)
    if store is None:
        return True
    seen = store.inputs_changed is not None
    try:
        store.check()
    except CheckpointError as exc:
        if not seen:
            run.notify("checkpoint_inputs_changed", error=str(exc))
        return False
    return True


def record_unit(
    run: Any,
    unit: str,
    events: Sequence[BaseModel],
    *,
    state: Mapping[str, Any] | None = None,
) -> bool:
    """Save *unit* to the run's checkpoint, if it has one, and say whether it was saved.

    A write that fails is reported on the run as ``checkpoint_write_failed`` and the run
    goes on: the file keeps its last complete state, so a resume repeats that unit. Nothing
    is saved once the checkpoint's inputs changed (:func:`check_inputs`).
    """
    store = getattr(run, "_checkpoint", None)
    if store is None or not check_inputs(run):
        return False
    try:
        store.record(unit, events, state=state)
    except CheckpointError as exc:
        run.notify("checkpoint_write_failed", unit=unit, error=str(exc))
        return False
    return True
