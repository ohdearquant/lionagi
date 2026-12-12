# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""``li state runs``: list run directories by age, and remove a finished one by id.

A run's directory under ``RUNS_ROOT`` holds its manifest, checkpoint and artifacts, and for
a written graph its scope workspaces. Whether a run has finished is read from the store
and from the run's own ``run.json``: every session recorded against the run id must be in a
terminal status, and a status the run.json records must be terminal too. A run that starts
its sessions one after another and takes no execution lease has no open session between
two of them, so ended sessions alone do not show that it finished. With no session in the
store the run.json decides alone, with no readable run.json the store does, and a run
neither records a status for is unknown and refused. Store rows are never touched here;
removing them is ``li state prune``'s job.
"""

from __future__ import annotations

import errno
import json
import os
import shutil
import stat
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import argparse

__all__ = (
    "RunEntry",
    "RunRemovalError",
    "RunStatus",
    "list_run_dirs",
    "remove_run_dir",
    "run_runs_command",
)

_DAY_SECONDS = 86_400.0
# The verb that settles a session whose process died before it recorded an end.
_SETTLE_VERB = "li state doctor"
# What a run.json left at a live status by a process that died has to settle it.
_UNSETTLED_MANIFEST = (
    "A run whose process died leaves its run.json at that status. "
    f"`{_SETTLE_VERB}` settles it once every session the store records for the run has "
    "ended and every process those sessions recorded is gone; with no session in the store, "
    "`li kill` settles it, and only for a run that recorded its persistence as degraded."
)


class RunRemovalError(Exception):
    """A removal that was refused, or one that did not finish; the message says which."""


@dataclass(frozen=True, slots=True)
class RunStatus:
    """What the store and the run's manifest record about whether a run ended.

    ``source`` is ``"store"``, ``"manifest"``, ``"store+manifest"`` or ``"none"``. With
    ``"store+manifest"`` every session in the store has ended (the last with
    ``store_status``) while the manifest records ``status``, which has not; with ``"none"``
    nothing records a status and ``status`` is ``None``.
    """

    status: str | None
    terminal: bool
    source: str
    ended_at: float | None
    store_status: str | None = None


@dataclass(frozen=True, slots=True)
class RunEntry:
    """One run directory in a listing. ``age_basis`` says what its age is measured from:
    ``"ended"`` (the recorded end) or ``"modified"`` (the directory's modification time,
    for a run with no recorded end). ``size_bytes`` is ``None`` when part of the tree
    could not be read."""

    run_id: str
    status: RunStatus
    age_days: float
    age_basis: str
    size_bytes: int | None


def _runs_root() -> Path:
    # Read when called, so a configured or patched root is the one acted on.
    from lionhub.orchestration import runs

    return runs.RUNS_ROOT


def _finite_time(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    value = float(value)
    return value if value == value and value not in (float("inf"), float("-inf")) else None


def _read_manifest(run_dir: Path, run_id: str) -> dict[str, Any] | None:
    """The run's own manifest, or ``None`` when it is missing, unreadable, malformed or
    names another run."""
    from lionhub.orchestration.runs import _manifest_run_id_matches

    try:
        data = json.loads((run_dir / "run.json").read_text())
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    if not isinstance(data, dict) or not _manifest_run_id_matches(run_id, data):
        return None
    return data


async def run_status(db: Any | None, run_id: str, run_dir: Path) -> RunStatus:
    """Whether run *run_id* has ended, by the store's sessions for the run and the manifest
    in *run_dir*. A session that has not ended means the run has not. When every session has
    ended, a status the manifest records must have ended too: a run that starts its sessions
    one after another holds none open between two of them, and only its manifest still says
    it is running. A missing or unreadable manifest leaves the store's answer, and with no
    session in the store the manifest decides alone. *db* is ``None`` when there is no
    store."""
    from lionhub.state.db import SESSION_TERMINAL_STATUSES

    rows = await db.get_sessions_for_run(run_id) if db is not None else []
    manifest = _read_manifest(run_dir, run_id)
    status = manifest.get("status") if manifest is not None else None
    if not isinstance(status, str):
        status = None
    if rows:
        open_rows = [row for row in rows if row.get("status") not in SESSION_TERMINAL_STATUSES]
        if open_rows:
            return RunStatus(open_rows[0].get("status"), False, "store", None)
        store_status = rows[-1].get("status")
        if status is not None and status not in SESSION_TERMINAL_STATUSES:
            return RunStatus(status, False, "store+manifest", None, store_status)
        ends = [end for row in rows if (end := _finite_time(row.get("ended_at"))) is not None]
        return RunStatus(store_status, True, "store", max(ends) if ends else None)
    if status is None:
        return RunStatus(None, False, "none", None)
    terminal = status in SESSION_TERMINAL_STATUSES
    ended_at = _finite_time(manifest.get("ended_at")) if terminal else None
    return RunStatus(status, terminal, "manifest", ended_at)


def _refusal(run_id: str, status: RunStatus) -> str | None:
    if status.terminal:
        return None
    if status.source == "none":
        return (
            f"run {run_id} has no session in the store and no readable status in its run.json, "
            "so whether it finished is unknown; it is refused. Nothing was removed."
        )
    if status.source == "store":
        return (
            f"run {run_id} has a session in the store with status {status.status!r}, so it "
            f"has not finished. A session whose process died stays at that status until "
            f"`{_SETTLE_VERB}` settles it. Nothing was removed."
        )
    if status.source == "store+manifest":
        return (
            f"run {run_id}: every session the store records for it has ended (the last with "
            f"status {status.store_status!r}), but its run.json records status "
            f"{status.status!r}. A run that starts its sessions one after another has none "
            "open between two of them, so the store alone does not show that it finished, "
            f"and it is refused. {_UNSETTLED_MANIFEST} Nothing was removed."
        )
    return (
        f"run {run_id} has no session in the store and its run.json records status "
        f"{status.status!r}, so it has not finished. {_UNSETTLED_MANIFEST} Nothing was "
        "removed."
    )


def _checked_run_dir(run_id: str, root: Path) -> Path:
    """The run's directory, refused unless *run_id* names a real directory of its own
    directly under *root*. Nothing is created: the lease, which would create the
    directory, is taken only after this."""
    from lionhub.orchestration.runs import _resolved_run_state_dir

    path = _resolved_run_state_dir(run_id, runs_root=root)
    if path is None:
        raise RunRemovalError(
            f"{run_id!r} does not name a run directory of its own under {root}; "
            "give the run's full id. Nothing was removed."
        )
    try:
        mode = os.lstat(path).st_mode
    except FileNotFoundError:
        raise RunRemovalError(f"no run directory {path}. Nothing was removed.") from None
    except OSError as exc:
        raise RunRemovalError(
            f"cannot read {path}: {exc.strerror or type(exc).__name__}. Nothing was removed."
        ) from exc
    if stat.S_ISLNK(mode) or not stat.S_ISDIR(mode):
        raise RunRemovalError(
            f"{path} is not a directory of its own (a link or a file); it is not removed."
        )
    return path


def _left_in(path: Path) -> str:
    try:
        names = sorted(os.listdir(path))
    except OSError as exc:
        return f"(cannot list it: {exc.strerror or type(exc).__name__})"
    return ", ".join(names) if names else "(nothing)"


def _remove_contents(path: Path, keep: str) -> None:
    """Remove every entry of *path* but *keep*, following no link. Every entry is
    attempted; any failure is raised afterwards, naming what is left."""
    failures: list[str] = []
    for name in sorted(os.listdir(path)):
        if name == keep:
            continue
        child = path / name
        try:
            if stat.S_ISDIR(os.lstat(child).st_mode):
                shutil.rmtree(child)
            else:
                os.unlink(child)
        except FileNotFoundError:
            continue
        except OSError as exc:
            failures.append(f"{name}: {exc.strerror or type(exc).__name__}")
    if failures:
        raise RunRemovalError(
            f"could not remove all of {path} ({'; '.join(failures)}). Left in it: "
            f"{_left_in(path)}. Its lease file is kept, so the run stays refusable until "
            "the rest is removed."
        )


async def remove_run_dir(run_id: str, db: Any | None, *, root: Path | None = None) -> Path:
    """Remove finished run *run_id*'s directory and return its path.

    Refused, with nothing removed, unless *run_id* is the exact name of a real directory
    under the runs root, the run has finished (:func:`run_status`), and its execution
    lease is free. The status is read again under the lease, so a start that took the run
    between the two reads is refused too. Under the lease everything but the lease file
    is removed, then the lease file is unlinked while still held and the directory
    removed, and only then is the lease released: a resume arriving in that gap is either
    refused by the held lease or recreates the directory, which is reported.

    Raises:
        RunRemovalError: the removal was refused, or did not finish.
    """
    from lionhub.orchestration.flow.checkpoint import (
        RUN_LEASE_FILENAME,
        FlowResumeError,
        hold_run_lease,
    )

    root = _runs_root() if root is None else root
    path = _checked_run_dir(run_id, root)
    if (why := _refusal(run_id, await run_status(db, run_id, path))) is not None:
        raise RunRemovalError(why)
    try:
        with hold_run_lease(path):
            if (why := _refusal(run_id, await run_status(db, run_id, path))) is not None:
                raise RunRemovalError(why)
            _remove_contents(path, keep=RUN_LEASE_FILENAME)
            os.unlink(path / RUN_LEASE_FILENAME)
            try:
                os.rmdir(path)
            except OSError as exc:
                if exc.errno in (errno.ENOTEMPTY, errno.EEXIST):
                    raise RunRemovalError(
                        f"{path} was recreated by a concurrent start while it was being "
                        f"removed; it now holds: {_left_in(path)}."
                    ) from None
                raise RunRemovalError(
                    f"could not remove the emptied directory {path}: "
                    f"{exc.strerror or type(exc).__name__}."
                ) from exc
    except FlowResumeError as exc:
        raise RunRemovalError(f"{exc} Nothing was removed.") from None
    if os.path.lexists(path):
        raise RunRemovalError(
            f"{path} was recreated by a concurrent start after it was removed; "
            "that run's files are left in place."
        )
    return path


def _tree_size(path: Path) -> int | None:
    total = 0
    failed = False

    def note_failure(_exc: OSError) -> None:
        nonlocal failed
        failed = True

    for directory, dirnames, filenames in os.walk(path, onerror=note_failure):
        for name in (*dirnames, *filenames):
            try:
                total += os.lstat(os.path.join(directory, name)).st_size
            except OSError:
                failed = True
    return None if failed else total


async def list_run_dirs(
    db: Any | None,
    *,
    older_than_days: float | None = None,
    root: Path | None = None,
    now: float | None = None,
) -> tuple[int, list[RunEntry]]:
    """Scan the runs root; return how many run directories it holds and those older than
    *older_than_days* (all of them when ``None``), oldest first.

    A missing root holds no runs. A root that exists and cannot be listed raises the
    ``OSError``: an empty answer would read as "no runs".
    """
    root = _runs_root() if root is None else root
    now = time.time() if now is None else now
    try:
        names = sorted(os.listdir(root))
    except FileNotFoundError:
        return 0, []
    scanned = 0
    entries: list[RunEntry] = []
    for name in names:
        path = root / name
        try:
            info = os.lstat(path)
        except FileNotFoundError:
            continue
        if not stat.S_ISDIR(info.st_mode):
            continue
        scanned += 1
        status = await run_status(db, name, path)
        if status.ended_at is not None:
            basis, since = "ended", status.ended_at
        else:
            basis, since = "modified", info.st_mtime
        age_days = max(0.0, (now - since) / _DAY_SECONDS)
        if older_than_days is not None and age_days <= older_than_days:
            continue
        entries.append(RunEntry(name, status, age_days, basis, _tree_size(path)))
    entries.sort(key=lambda entry: (-entry.age_days, entry.run_id))
    return scanned, entries


def _format_size(size: int | None) -> str:
    if size is None:
        return "?"
    value = float(size)
    for unit in ("B", "KiB", "MiB", "GiB"):
        if value < 1024 or unit == "GiB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} GiB"


def _plural(count: int | float, one: str, many: str) -> str:
    return f"{count:g} {one if count == 1 else many}"


async def _with_store(action):
    """Run *action(db)* with the store open for reading; ``db`` is ``None`` when there is
    no store. A store that exists and will not open raises :class:`RunRemovalError`."""
    from lionhub.serve.cli import machine

    async with machine.readonly_state_db() as (db, why):
        if db is None and why.get("reason_code") != machine.REASON_NOT_FOUND:
            raise RunRemovalError(
                f"the state store could not be read ({why.get('detail')}), so whether a "
                "run finished cannot be checked."
            )
        return await action(db)


def run_runs_command(args: argparse.Namespace) -> int:
    """``li state runs list`` and ``li state runs remove``."""
    from lionagi.ln.concurrency import run_async
    from lionhub.orchestration.console import log_error

    root = _runs_root()
    if args.runs_command == "remove":
        try:
            path = run_async(_with_store(lambda db: remove_run_dir(args.run_id, db, root=root)))
        except RunRemovalError as exc:
            log_error(str(exc))
            return 1
        print(f"removed {path}")
        return 0

    older = args.older_than
    try:
        scanned, entries = run_async(
            _with_store(lambda db: list_run_dirs(db, older_than_days=older, root=root))
        )
    except RunRemovalError as exc:
        log_error(str(exc))
        return 1
    except OSError as exc:
        log_error(f"cannot list {root}: {exc.strerror or type(exc).__name__}")
        return 1
    head = f"{_plural(scanned, 'run directory', 'run directories')} scanned under {root}"
    if older is None:
        head += "; listing all of them" if root.exists() else " (it does not exist)"
    else:
        head += f"; {len(entries)} older than {_plural(older, 'day', 'days')}"
    print(head)
    if not entries:
        return 0
    print("run_id\tstatus\tsource\tage\tsize")
    for entry in entries:
        status = entry.status.status or "unknown"
        if entry.status.store_status is not None:
            status = f"{status} (store: {entry.status.store_status})"
        age = f"{entry.age_days:.1f}d {entry.age_basis}"
        print(
            f"{entry.run_id}\t{status}\t{entry.status.source}\t{age}\t"
            f"{_format_size(entry.size_bytes)}"
        )
    return 0
