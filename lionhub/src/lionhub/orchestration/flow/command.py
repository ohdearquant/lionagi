# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Command nodes of a version 2 written graph (ADR-0069 Amendment 6 H3).

A command node names an argv and a deadline, and the host approves it in the global settings
file's ``flow_commands``. :func:`read_flow_commands` reads and checks that list, and
:func:`approve_command` matches a node to one entry at submit and records the executable's
resolved path and sha256. :func:`check_before_launch` repeats both checks before each launch.
:func:`run_command` starts the command in a new session with an environment built here,
reads both pipes as they fill, keeping the last :data:`KEPT_STREAM_BYTES` of each, and ends
its process group at the deadline or on cancellation. :func:`end_recorded_group` and
:func:`recorded_group_gone` are what a resume does with a command it finds started and not
ended (H9).
"""

from __future__ import annotations

import asyncio
import base64
import errno
import hashlib
import json
import os
import signal
import stat
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from lionagi.libs.path_safety import validate_path_component
from lionagi.ln._proc import (
    _PROCESS_GROUP_MARKER,
    GroupLaunch,
    _await_child_exit,
    _group_has_members,
    _group_member_identities,
    _marker_matches,
    _pinned_group_identity,
    aterminate_process_group,
    capture_group_witnesses,
    live_group_members,
    observe_process_group_leader,
    prepare_process_group_env,
    safe_pgid_value,
    signal_group_if_witnessed,
    start_time_matches,
    terminate_process_group,
)
from lionagi.ln.concurrency import CancelScope, move_on_after
from lionagi.service._admission_notice import _flow_attempt

if TYPE_CHECKING:
    from lionhub.tools._seatbelt import SeatbeltPolicy

__all__ = (
    "END_GRACE_SECONDS",
    "FLOW_COMMANDS_KEY",
    "KEPT_STREAM_BYTES",
    "MAX_DEADLINE_SECONDS",
    "PIPE_GRACE_SECONDS",
    "RESERVED_ENV_NAMES",
    "CommandApprovalError",
    "approve_command",
    "build_command_env",
    "check_before_launch",
    "end_recorded_group",
    "make_execution_dirs",
    "make_private_dirs",
    "make_scope_workspace",
    "make_workspace",
    "not_run_result",
    "open_private_dirs",
    "read_flow_commands",
    "recorded_group_gone",
    "resolve_executable",
    "run_command",
    "run_command_node",
    "scope_workspace_path",
    "settings_label",
    "uncertain_result",
    "valid_command_record",
    "workspace_replaced",
    "write_input_file",
)

FLOW_COMMANDS_KEY = "flow_commands"
MAX_DEADLINE_SECONDS = 3600
# Each stream keeps its last this many bytes; the earlier ones are counted, not kept.
KEPT_STREAM_BYTES = 65_536
# SIGTERM, then SIGKILL this long after, at the deadline, on cancellation and on a resume.
END_GRACE_SECONDS = 1.0
# How long the pipes are still read once the leader has exited or the group has been ended.
PIPE_GRACE_SECONDS = 1.0
DEFAULT_PATH = "/usr/bin:/bin:/usr/sbin:/sbin"
DEFAULT_LOCALE = "en_US.UTF-8"
# The variables lionagi sets for every command. The last is lionagi's own: the private token
# that tells the command's process group from another that later takes its number.
RESERVED_ENV_NAMES = (
    "HOME",
    "TMPDIR",
    "FLOW_INPUT_FILE",
    "FLOW_OUTPUT_DIR",
    _PROCESS_GROUP_MARKER,
)
_ENTRY_KEYS = ("argv", "network", "max_deadline_seconds", "env")
_READ_CHUNK = 65_536
_POLL_SECONDS = 0.02


class CommandApprovalError(ValueError):
    """A command node, or the host's ``flow_commands`` list, is refused. ``rule`` names the rule."""

    def __init__(self, rule: str, message: str) -> None:
        super().__init__(message)
        self.rule = rule


def settings_label() -> str:
    """The global settings file, as a refusal names it."""
    from lionagi.settings import user_settings_path

    return str(user_settings_path(check=False))


def _deadline_in_range(value: Any) -> bool:
    return type(value) is int and 1 <= value <= MAX_DEADLINE_SECONDS


def read_flow_commands() -> list[dict[str, Any]]:
    """The host's ``flow_commands`` entries, each checked and written out whole.

    Read from the global settings file only, never a project file. Each entry comes back as
    ``{"argv", "network", "max_deadline_seconds", "env"}``: ``network`` is false and ``env``
    empty where the entry leaves them out, and ``max_deadline_seconds`` is None. A malformed
    entry is refused naming its index and field, and so is an entry whose ``argv`` repeats an
    earlier one's, since a node equal to both could not say which approval it runs under.
    """
    import yaml

    from lionagi._errors import ConfigurationError
    from lionagi.settings import load_global_settings_layer

    where = settings_label()
    try:
        document = load_global_settings_layer()
    except (OSError, ValueError, yaml.YAMLError, ConfigurationError) as exc:
        raise CommandApprovalError(
            "command-settings", f"the settings file {where} cannot be read: {exc}"
        ) from None
    if not isinstance(document, dict):
        raise CommandApprovalError(
            "command-settings", f"the settings file {where} does not hold a mapping"
        )
    raw = document.get(FLOW_COMMANDS_KEY)
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise CommandApprovalError(
            "command-settings", f"{where}: {FLOW_COMMANDS_KEY} must be a list of entries"
        )
    entries: list[dict[str, Any]] = []
    for index, item in enumerate(raw):
        name = f"{where}: {FLOW_COMMANDS_KEY}[{index}]"
        entry = _entry(item, name)
        for earlier, seen in enumerate(entries):
            if seen["argv"] == entry["argv"]:
                raise CommandApprovalError(
                    "command-settings",
                    f"{name}.argv repeats {FLOW_COMMANDS_KEY}[{earlier}].argv; an argv is "
                    "approved by one entry",
                )
        entries.append(entry)
    return entries


def _entry(raw: Any, name: str) -> dict[str, Any]:
    """One ``flow_commands`` entry, checked, with its optional fields filled in."""
    if not isinstance(raw, dict):
        raise CommandApprovalError("command-settings", f"{name} is not a mapping")
    unknown = sorted(str(key) for key in raw if key not in _ENTRY_KEYS)
    if unknown:
        raise CommandApprovalError(
            "command-settings", f"{name} has key(s) an entry does not take: {', '.join(unknown)}"
        )
    argv = raw.get("argv")
    if (
        not isinstance(argv, list)
        or not argv
        or not all(isinstance(arg, str) and "\0" not in arg for arg in argv)
    ):
        raise CommandApprovalError(
            "command-settings", f"{name}.argv must be a non-empty list of strings"
        )
    if not os.path.isabs(argv[0]):
        raise CommandApprovalError(
            "command-settings", f"{name}.argv[0] must be an absolute path, and is {argv[0]!r}"
        )
    network = raw.get("network", False)
    if type(network) is not bool:
        raise CommandApprovalError("command-settings", f"{name}.network must be true or false")
    limit = raw.get("max_deadline_seconds")
    if "max_deadline_seconds" in raw and not _deadline_in_range(limit):
        raise CommandApprovalError(
            "command-settings",
            f"{name}.max_deadline_seconds must be an integer from 1 to {MAX_DEADLINE_SECONDS}",
        )
    env = raw.get("env", {})
    if not isinstance(env, dict) or not all(
        isinstance(key, str) and isinstance(value, str) for key, value in env.items()
    ):
        raise CommandApprovalError(
            "command-env", f"{name}.env must be a map of variable names to strings"
        )
    for key, value in env.items():
        if key in RESERVED_ENV_NAMES:
            raise CommandApprovalError(
                "command-env", f"{name}.env names {key}, which lionagi sets for every command"
            )
        if not key or "=" in key or "\0" in key or "\0" in value:
            raise CommandApprovalError(
                "command-env",
                f"{name}.env holds {key!r}, which a process environment cannot carry",
            )
    return {"argv": list(argv), "network": network, "max_deadline_seconds": limit, "env": dict(env)}


def resolve_executable(path: str) -> tuple[str, str]:
    """The path *path* resolves to and the sha256 of the regular file there.

    The file is opened at the resolved path without following a link and without blocking,
    checked on the open descriptor, and hashed from it.
    """
    if not os.path.isabs(path):
        raise CommandApprovalError(
            "command-executable", f"the executable {path!r} is not an absolute path"
        )
    resolved = os.path.realpath(path)
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(resolved, flags)
    except OSError as exc:
        raise CommandApprovalError(
            "command-executable",
            f"the executable {path!r} cannot be opened at {resolved!r}: {exc.strerror}",
        ) from None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise CommandApprovalError(
                "command-executable",
                f"the executable {path!r} resolves to {resolved!r}, which is not a regular file",
            )
        digest = hashlib.sha256()
        while chunk := os.read(fd, 1 << 20):
            digest.update(chunk)
    finally:
        os.close(fd)
    return resolved, digest.hexdigest()


def approve_command(
    argv: Sequence[str], deadline_seconds: int, entries: Sequence[Mapping[str, Any]]
) -> dict[str, Any]:
    """The plan's record of a command node the host approves, or a refusal.

    The node's argv must equal one entry's exactly and its deadline must not exceed the entry's
    ``max_deadline_seconds`` (or :data:`MAX_DEADLINE_SECONDS` when the entry sets none). The
    record holds the argv, the deadline, the matched entry whole, and the resolved path and
    sha256 of the executable; every launch uses it.
    """
    wanted = list(argv)
    entry = next((dict(entry) for entry in entries if entry["argv"] == wanted), None)
    if entry is None:
        raise CommandApprovalError(
            "command-unapproved",
            f"the argv {wanted!r} equals no {FLOW_COMMANDS_KEY} entry in {settings_label()}",
        )
    limit = entry["max_deadline_seconds"] or MAX_DEADLINE_SECONDS
    if deadline_seconds > limit:
        raise CommandApprovalError(
            "command-deadline",
            f"deadline_seconds {deadline_seconds} is more than the {limit} its "
            f"{FLOW_COMMANDS_KEY} entry allows",
        )
    executable, digest = resolve_executable(wanted[0])
    return {
        "argv": wanted,
        "deadline_seconds": deadline_seconds,
        "entry": entry,
        "executable": executable,
        "sha256": digest,
    }


def check_before_launch(record: Mapping[str, Any]) -> tuple[str, str] | None:
    """Why the command *record* names may not start now, as ``(reason, message)``, or None.

    Its first argument is resolved and the file hashed again: a different path or digest is
    ``command.changed``. The settings file is then read only to withdraw: without an entry equal
    to the recorded one, the reason is ``command.withdrawn``. A launch runs the recorded path, the
    one checked here.
    """
    first = record["argv"][0]
    try:
        executable, digest = resolve_executable(first)
    except CommandApprovalError as exc:
        return "command.changed", str(exc)
    if executable != record["executable"] or digest != record["sha256"]:
        return (
            "command.changed",
            f"the executable {first!r} resolves to {executable!r} with sha256 {digest}, and "
            f"the plan recorded {record['executable']!r} with sha256 {record['sha256']}",
        )
    try:
        entries = read_flow_commands()
    except CommandApprovalError as exc:
        return "command.withdrawn", f"the approval cannot be read again: {exc}"
    if dict(record["entry"]) not in entries:
        return (
            "command.withdrawn",
            f"{settings_label()} no longer holds the {FLOW_COMMANDS_KEY} entry the plan "
            f"recorded for {record['argv']!r}",
        )
    return None


def build_command_env(
    entry_env: Mapping[str, str],
    *,
    home: str,
    tmpdir: str,
    input_file: str,
    output_dir: str,
) -> dict[str, str]:
    """The whole environment a command starts with; nothing of the flow's own is inherited.

    ``PATH`` and the locale first, then the four variables lionagi sets, then the approval's
    ``env``, which may replace ``PATH`` and the locale and add variables but may not name one
    of :data:`RESERVED_ENV_NAMES`. :func:`run_command` adds the process group token.
    """
    env = {
        "PATH": DEFAULT_PATH,
        "LANG": DEFAULT_LOCALE,
        "HOME": home,
        "TMPDIR": tmpdir,
        "FLOW_INPUT_FILE": input_file,
        "FLOW_OUTPUT_DIR": output_dir,
    }
    for key, value in entry_env.items():
        if key in RESERVED_ENV_NAMES:
            raise CommandApprovalError(
                "command-env", f"the approval's env names {key}, which lionagi sets itself"
            )
        env[key] = value
    return env


def _private_dir(path: Path, *, exist_ok: bool) -> Path:
    try:
        path.mkdir(mode=0o700)
    except FileExistsError:
        if not exist_ok:
            raise
    info = os.lstat(path)
    if not stat.S_ISDIR(info.st_mode):
        raise NotADirectoryError(f"{path} is not a directory")
    os.chmod(path, 0o700)
    return path


_BELOW_FLAGS = (
    os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
)


def open_private_dirs(root: Path, segments: Sequence[str]) -> int:
    """The directory *segments* name below *root*, made one segment at a time, returned open.

    A segment that is empty, ``.`` or ``..``, starts with a dot or holds a separator is
    refused (ValueError), so a qualified node id (ADR-0069 Amendment 6 H4) always names a
    directory under *root*, one level per segment, and never one beside or above it. Every
    segment is checked before any directory is made, so a refused id leaves nothing behind.
    *root* is opened as given; each segment is then made owner-only where it is missing and
    opened from the descriptor of the directory above it, without following a link. A
    segment that is a link or not a directory, whether it was there before the walk or put
    there during it, raises NotADirectoryError and is never followed, so what is done through
    the descriptor returned stays below *root*.
    """
    for segment in segments:
        validate_path_component(segment, "id segment")
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_CLOEXEC", 0))
    path = root
    try:
        for segment in segments:
            path = path / segment
            try:
                os.mkdir(segment, 0o700, dir_fd=fd)
            except FileExistsError:
                pass
            try:
                below = os.open(segment, _BELOW_FLAGS, dir_fd=fd)
            except OSError as exc:
                if exc.errno in (errno.ENOTDIR, errno.ELOOP):
                    raise NotADirectoryError(f"{path} is not a directory") from exc
                raise
            os.close(fd)
            fd = below
    except BaseException:
        os.close(fd)
        raise
    return fd


def make_private_dirs(root: Path, segments: Sequence[str]) -> Path:
    """The directory *segments* name below *root*, made as :func:`open_private_dirs` makes
    it, one segment at a time and never through a link."""
    os.close(open_private_dirs(root, segments))
    return root.joinpath(*segments)


def _scope_segments(scope: str) -> list[str]:
    parts = scope.split("/") if scope else []
    if len(parts) % 2:
        raise ValueError(f"{scope!r} names no scope: a scope is pairs of flow node and item")
    segments: list[str] = []
    for flow_node, item in zip(parts[::2], parts[1::2], strict=True):
        segments += ["scopes", flow_node, item]
    return [validate_path_component(segment, "id segment") for segment in segments]


def scope_workspace_path(state_root: Path, scope: str) -> Path:
    """Where the workspace of *scope* is, under a run's *state_root* (ADR-0069 Amendment 6 H6).

    The run's own scope (``""``) has ``workspace``; an item ``<flow node>/<item>`` has
    ``scopes/<flow node>/<item>/workspace`` below the directory of the scope holding its flow
    node, so a nested item's sits under its parent's. Nothing is made.
    """
    return state_root.joinpath(*_scope_segments(scope), "workspace")


def make_scope_workspace(state_root: Path, scope: str) -> dict[str, Any]:
    """Make the workspace of *scope* where :func:`scope_workspace_path` puts it, each
    directory above it with :func:`make_private_dirs`, and return its record."""
    parent = make_private_dirs(state_root, _scope_segments(scope))
    return make_workspace(parent / "workspace")


def make_workspace(path: Path) -> dict[str, Any]:
    """Make the scope workspace at *path*, owner-only, and return its record.

    The record names the path and the directory's device and inode, which
    :func:`workspace_replaced` compares before each command starts.
    """
    _private_dir(path, exist_ok=False)
    info = os.lstat(path)
    return {"path": str(path), "device": info.st_dev, "inode": info.st_ino}


def workspace_replaced(record: Mapping[str, Any]) -> str | None:
    """Why the workspace *record* names is not the directory made for it, or None."""
    path = record["path"]
    try:
        info = os.lstat(path)
    except OSError as exc:
        return f"the workspace {path} cannot be read: {exc.strerror}"
    if not stat.S_ISDIR(info.st_mode) or (info.st_dev, info.st_ino) != (
        record["device"],
        record["inode"],
    ):
        return f"the workspace {path} is not the directory the run made"
    return None


def make_execution_dirs(root: Path, node_id: str, execution: int) -> dict[str, Path]:
    """Fresh, owner-only directories for one execution of a command, at
    ``root/<node_id>/<execution>``, a qualified node id taking one directory per segment.

    *root* and the node's directories are made when missing; the execution's must not exist
    yet. It holds the input file, which no write root of the command contains, and
    ``scratch``, the command's private temporary directory, holding its ``HOME`` and its
    ``TMPDIR``.
    """
    base = make_private_dirs(_private_dir(root, exist_ok=True), node_id.split("/"))
    base = base / str(execution)
    _private_dir(base, exist_ok=False)
    scratch = _private_dir(base / "scratch", exist_ok=False)
    return {
        "input": base / "input.json",
        "scratch": scratch,
        "home": _private_dir(scratch / "home", exist_ok=False),
        "tmp": _private_dir(scratch / "tmp", exist_ok=False),
    }


def write_input_file(path: Path, document: Mapping[str, Any]) -> None:
    """Write the command's input file at *path*: created here, read-only, never followed."""
    data = json.dumps(document, default=str).encode()
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    fd = os.open(path, flags, 0o400)
    try:
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view) :]
    finally:
        os.close(fd)


def not_run_result(deadline_seconds: int, reason: str, message: str) -> dict[str, Any]:
    """The result of a command that did not run: refused before its launch, or not launched."""
    return {
        "status": "failed",
        "reason": reason,
        "message": message,
        "exit_code": None,
        "signal": None,
        "elapsed_seconds": 0.0,
        "deadline_seconds": deadline_seconds,
        "stdout": "",
        "stderr": "",
        "stdout_omitted": 0,
        "stderr_omitted": 0,
        "stdout_cut": False,
        "stderr_cut": False,
        "group_gone": None,
    }


class _Capture:
    """One pipe, read as it fills, keeping its last :data:`KEPT_STREAM_BYTES`."""

    def __init__(self, loop: asyncio.AbstractEventLoop, fd: int) -> None:
        self._loop = loop
        self._fd = fd
        self.kept = bytearray()
        self.read = 0
        self.ended: asyncio.Future[None] = loop.create_future()
        os.set_blocking(fd, False)
        loop.add_reader(fd, self._on_readable)

    def _on_readable(self) -> None:
        try:
            chunk = os.read(self._fd, _READ_CHUNK)
        except (BlockingIOError, InterruptedError):
            return
        except OSError:
            chunk = b""
        if not chunk:
            self._stop()
            if not self.ended.done():
                self.ended.set_result(None)
            return
        self.read += len(chunk)
        self.kept += chunk
        if len(self.kept) > KEPT_STREAM_BYTES:
            del self.kept[: len(self.kept) - KEPT_STREAM_BYTES]

    def _stop(self) -> None:
        if self._fd >= 0:
            self._loop.remove_reader(self._fd)
            os.close(self._fd)
            self._fd = -1

    def close(self) -> bool:
        """Stop reading; True when the stream had reached its end, False when it is cut."""
        ended = self.ended.done()
        self._stop()
        return ended

    @property
    def omitted(self) -> int:
        return self.read - len(self.kept)


async def _to_the_end(work: Awaitable[Any]) -> Any:
    """Await *work* to its end even when this task is cancelled meanwhile, then raise the cancel.

    Ending a group waits a grace after SIGTERM before SIGKILL, and a cancel landing in that
    wait would leave a member that ignores SIGTERM running.
    """
    task = asyncio.ensure_future(work)
    cancel: BaseException | None = None
    with CancelScope(shield=True):
        while not task.done():
            try:
                await asyncio.wait({task})
            except asyncio.CancelledError as exc:
                cancel = exc
    if cancel is not None:
        raise cancel
    return task.result()


async def _end_leader_and_group(
    proc: asyncio.subprocess.Process, leader_created: float | None, marker: str
) -> None:
    """SIGTERM the group of a leader still running, then SIGKILL after the grace."""
    if proc.returncode is not None:
        return
    witnesses = (
        capture_group_witnesses(
            proc, expected_leader_created=leader_created, expected_marker=marker
        )
        if leader_created is not None
        else ()
    )
    await aterminate_process_group(proc, grace=END_GRACE_SECONDS, group_witnesses=witnesses)


async def _wait_group_empty(pgid: int, seconds: float) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + seconds
    while _group_has_members(pgid) and loop.time() < deadline:
        await asyncio.sleep(_POLL_SECONDS)


async def _end_rest_of_group(proc: asyncio.subprocess.Process, marker: str) -> bool:
    """Whether the group of a leader that has exited is confirmed empty, after ending the rest.

    With the leader gone, a live member carrying this launch's token is what tells this group
    from another that took its number since, so only such members are signalled.
    """
    pgid = safe_pgid_value(proc.pid)
    if pgid is None or proc.returncode is None:
        return False
    for sig in (signal.SIGTERM, signal.SIGKILL):
        if not _group_has_members(pgid):
            return True
        members, _ = live_group_members(pgid, marker_var=_PROCESS_GROUP_MARKER)
        marked = tuple(
            (pid, created)
            for pid, created, value, value_read in members
            if value_read and _marker_matches(value, marker)
        )
        if marked:
            signal_group_if_witnessed(pgid, marked, sig)
        await _wait_group_empty(pgid, END_GRACE_SECONDS)
    return not _group_has_members(pgid)


async def run_command(
    argv: Sequence[str],
    *,
    cwd: str | os.PathLike[str],
    env: Mapping[str, str],
    deadline_seconds: int,
    sandbox: SeatbeltPolicy | None,
    on_started: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
) -> dict[str, Any]:
    """Run *argv* and return its result mapping (ADR-0069 Amendment 6 H3).

    *argv* runs under *sandbox*'s policy, or as it is when *sandbox* is None. It starts in a
    new session, in *cwd*, with *env* and this launch's process group token as its whole
    environment, standard input from ``/dev/null`` and two pipes; every other descriptor of
    this process is closed in it. *on_started* is awaited with the group's id, the leader's
    pid and the leader's start time once the leader exists, before the deadline starts; a
    failure there ends the group and is raised.

    At the deadline or on cancellation the group gets SIGTERM, then SIGKILL after
    :data:`END_GRACE_SECONDS`. Once the leader has exited, any member left in its group that
    carries the token is ended the same way, and ``group_gone`` says whether the group is then
    confirmed empty. The pipes are read for at most :data:`PIPE_GRACE_SECONDS` more and closed;
    a stream still open then is reported cut. A cancellation is raised once the group has
    been ended.
    """
    launch = list(argv) if sandbox is None else sandbox.wrap(argv)
    child_env, marker = prepare_process_group_env(env)
    loop = asyncio.get_running_loop()
    out_read, out_write = os.pipe()
    err_read, err_write = os.pipe()
    started = time.monotonic()
    launch_error: OSError | None = None
    # Started through the group launcher, so the group keeps a member carrying the token
    # after the command has exited and left only a platform binary behind, whose
    # environment macOS does not disclose. The pid, start time and exit status are the
    # command's own.
    group_launch = GroupLaunch(launch)
    try:
        proc = await asyncio.create_subprocess_exec(
            *group_launch.argv,
            pass_fds=group_launch.pass_fds,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=out_write,
            stderr=err_write,
            cwd=os.fspath(cwd),
            env=child_env,
            start_new_session=True,
        )
    except OSError as exc:
        launch_error = exc
        group_launch.close()
    except BaseException:
        group_launch.close()
        os.close(out_read)
        os.close(err_read)
        raise
    finally:
        os.close(out_write)
        os.close(err_write)
    if launch_error is None:
        group_launch.started()
        leader_created = observe_process_group_leader(proc.pid, expected_marker=marker)
        try:
            launch_error = await group_launch.exec_error()
        except BaseException:
            witnesses = (
                capture_group_witnesses(
                    proc, expected_leader_created=leader_created, expected_marker=marker
                )
                if leader_created is not None
                else ()
            )
            terminate_process_group(proc, grace=None, group_witnesses=witnesses)
            group_launch.close()
            os.close(out_read)
            os.close(err_read)
            raise
        if launch_error is not None:
            # The launcher has ended the group it made; collect it.
            group_launch.close()
            await _to_the_end(proc.wait())
    if launch_error is not None:
        os.close(out_read)
        os.close(err_read)
        return not_run_result(
            deadline_seconds,
            "command.launch_failed",
            f"the command could not be started: {launch_error}",
        )

    stdout = _Capture(loop, out_read)
    stderr = _Capture(loop, err_read)
    try:
        timed_out = False
        try:
            if on_started is not None:
                await on_started({"pgid": proc.pid, "pid": proc.pid, "start_time": leader_created})
            with _flow_attempt("command") as observed:
                with move_on_after(deadline_seconds) as scope:
                    if observed:
                        observed.watch = (scope, "run_timeout")
                    await _await_child_exit(proc)
                left = time.monotonic()
            if scope.cancelled_caught:
                timed_out = True
                # If this clock won, the flow's cutoff must not restart H3.
                with CancelScope(shield=observed is not None):
                    await _end_leader_and_group(proc, leader_created, marker)
        except BaseException:
            await _to_the_end(_end_leader_and_group(proc, leader_created, marker))
            await _to_the_end(_end_rest_of_group(proc, marker))
            raise
        group_gone = await _to_the_end(_end_rest_of_group(proc, marker))
        pending = [capture.ended for capture in (stdout, stderr) if not capture.ended.done()]
        if pending:
            with move_on_after(PIPE_GRACE_SECONDS):
                await asyncio.wait(pending)
    finally:
        # The group has been read and ended, so the sentinel that proved it this launch's
        # can leave.
        group_launch.close()
        stdout_ended = stdout.close()
        stderr_ended = stderr.close()
    returncode = proc.returncode
    if timed_out:
        status = "timed_out"
    else:
        status = "completed" if returncode == 0 else "failed"
    return {
        "status": status,
        "exit_code": returncode if returncode is not None and returncode >= 0 else None,
        "signal": -returncode if returncode is not None and returncode < 0 else None,
        "elapsed_seconds": round(left - started, 3),
        "deadline_seconds": deadline_seconds,
        "stdout": base64.b64encode(bytes(stdout.kept)).decode("ascii"),
        "stderr": base64.b64encode(bytes(stderr.kept)).decode("ascii"),
        "stdout_omitted": stdout.omitted,
        "stderr_omitted": stderr.omitted,
        "stdout_cut": not stdout_ended,
        "stderr_cut": not stderr_ended,
        "group_gone": group_gone,
    }


def _recorded_group(group: Any) -> tuple[int, int, float] | None:
    """``(pgid, pid, start_time)`` from a recorded group, or None when it holds no group."""
    if not isinstance(group, Mapping):
        return None
    pgid, pid, start = group.get("pgid"), group.get("pid"), group.get("start_time")
    if type(pgid) is not int or type(pid) is not int or safe_pgid_value(pgid) is None:
        return None
    if isinstance(start, bool) or not isinstance(start, (int, float)):
        return None
    return pgid, pid, float(start)


def recorded_group_gone(group: Any) -> bool | None:
    """Whether no process holds the recorded group's id now; never signals anything.

    True when the id names no process. None when some process holds it, since nothing here
    can show that process is the command's, and when no group was recorded.
    """
    recorded = _recorded_group(group)
    if recorded is None:
        return None
    return None if _group_has_members(recorded[0]) else True


async def end_recorded_group(group: Any) -> bool | None:
    """End the recorded group of a command a resume found started and not ended (H9).

    Only while a live process has the recorded leader's pid and start time and leads the
    recorded group: its members are read while the leader brackets the read, the group gets
    SIGTERM, then SIGKILL after :data:`END_GRACE_SECONDS`, and the answer is whether the group
    is then empty. Otherwise nothing is signalled and the answer is
    :func:`recorded_group_gone`'s: True when no process holds the id, None when one does.
    """
    recorded = _recorded_group(group)
    if recorded is None:
        return None
    pgid, pid, start = recorded
    state, leader = _pinned_group_identity(pid, pgid)
    if (
        state != "found"
        or leader is None
        or pid != pgid
        or not start_time_matches(leader[1], start)
    ):
        return recorded_group_gone(group)
    members, _ = _group_member_identities(pgid)
    again, leader_again = _pinned_group_identity(pid, pgid)
    if again != "found" or leader_again != leader:
        return recorded_group_gone(group)
    witnesses = tuple(sorted({leader, *members}))
    for sig in (signal.SIGTERM, signal.SIGKILL):
        if not _group_has_members(pgid):
            return True
        signal_group_if_witnessed(pgid, witnesses, sig)
        await _wait_group_empty(pgid, END_GRACE_SECONDS)
    return not _group_has_members(pgid)


def uncertain_result(deadline_seconds: int, group_gone: bool | None) -> dict[str, Any]:
    """The result a resume records for a command it found started and not ended (H9)."""
    return {
        **not_run_result(
            deadline_seconds,
            "command.interrupted",
            "the run ended while the command was running, so how the command ended is unknown",
        ),
        "status": "uncertain",
        "group_gone": group_gone,
    }


_RECORD_KEYS = frozenset({"argv", "deadline_seconds", "entry", "executable", "sha256"})


def valid_command_record(record: Any) -> bool:
    """Whether *record* has the shape :func:`approve_command` gives, as a checkpoint must."""
    if not isinstance(record, dict) or set(record) != _RECORD_KEYS:
        return False
    raw = record["entry"]
    # A recorded entry is written out whole, so an entry that set no limit holds None, which
    # the settings file itself may not hold.
    if (
        isinstance(raw, dict)
        and "max_deadline_seconds" in raw
        and raw["max_deadline_seconds"] is None
    ):
        raw = {key: value for key, value in raw.items() if key != "max_deadline_seconds"}
    try:
        entry = _entry(raw, "the recorded entry")
    except CommandApprovalError:
        return False
    argv, digest = record["argv"], record["sha256"]
    limit = entry["max_deadline_seconds"] or MAX_DEADLINE_SECONDS
    return (
        entry == record["entry"]
        and argv == entry["argv"]
        and _deadline_in_range(record["deadline_seconds"])
        and record["deadline_seconds"] <= limit
        and isinstance(record["executable"], str)
        and os.path.isabs(record["executable"])
        and isinstance(digest, str)
        and len(digest) == 64
        and all(c in "0123456789abcdef" for c in digest)
    )


async def run_command_node(
    record: Mapping[str, Any],
    *,
    node_id: str,
    execution: int,
    results: Mapping[str, Any],
    workspace: Mapping[str, Any],
    output_dir: Path,
    executions_root: Path,
    deny_read: Sequence[str],
    on_started: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
    inputs: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """One execution of the approved command *record* names (ADR-0069 Amendment 6 H3).

    Before the launch the workspace must still be the directory the run made
    (``workspace.replaced``) and :func:`check_before_launch` must pass; otherwise the result
    says why and nothing starts. The execution's input file holds *inputs*, its scope's
    inputs, and *results*, by the id the node names them by, and the command runs from the workspace under :meth:`SeatbeltPolicy.for_command`, as
    ``[record["executable"], *argv[1:]]``: the path checked is the path launched.
    """
    from lionagi._errors import ConfigurationError
    from lionhub.tools._seatbelt import SeatbeltPolicy

    deadline = record["deadline_seconds"]
    replaced = workspace_replaced(workspace)
    if replaced is not None:
        return not_run_result(deadline, "workspace.replaced", replaced)
    refusal = check_before_launch(record)
    if refusal is not None:
        return not_run_result(deadline, *refusal)
    output_dir.parent.mkdir(parents=True, exist_ok=True)
    _private_dir(output_dir, exist_ok=True)
    dirs = make_execution_dirs(executions_root, node_id, execution)
    write_input_file(dirs["input"], {"inputs": dict(inputs or {}), "results": dict(results)})
    env = build_command_env(
        record["entry"]["env"],
        home=str(dirs["home"]),
        tmpdir=str(dirs["tmp"]),
        input_file=str(dirs["input"]),
        output_dir=str(output_dir),
    )
    try:
        policy = SeatbeltPolicy.for_command(
            workspace["path"],
            output_dir,
            dirs["scratch"],
            network=record["entry"]["network"],
            deny_read=deny_read,
        )
    except ConfigurationError as exc:
        return not_run_result(deadline, "command.launch_failed", str(exc))
    return await run_command(
        [record["executable"], *record["argv"][1:]],
        cwd=workspace["path"],
        env=env,
        deadline_seconds=deadline,
        sandbox=policy,
        on_started=on_started,
    )
