# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import asyncio
import builtins
import contextlib
import errno
import logging
import math
import os
import secrets
import selectors
import signal
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from functools import partial
from typing import Any, Literal, TypeVar

from anyio.lowlevel import checkpoint_if_cancelled

from .concurrency import move_on_after, shield, sleep
from .concurrency.errors import shield_quietly

# Two reads of a kernel tick clock for one process can differ in the last
# place, so a recorded start time is compared to a live one within this. Two
# LIVE reads of the same process must still compare exactly equal.
CREATE_TIME_TOLERANCE = 0.1
_PROCESS_GROUP_MARKER = "LIONAGI_INTERNAL_PROCESS_GROUP_TOKEN"
logger = logging.getLogger(__name__)

_SignalResult = TypeVar("_SignalResult")


class SignalGate:
    """Serialize release with synchronous identity checks and signal attempts.

    Never await or re-enter this gate from an action. A blocking identity check
    or signal can delay release; this gate provides ordering, not a deadline.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._released = False

    def run(self, action: Callable[[], _SignalResult], *, skipped: _SignalResult) -> _SignalResult:
        with self._lock:
            if self._released:
                return skipped
            return action()

    def release(self) -> None:
        with self._lock:
            self._released = True


def _guard_signal(
    gate: SignalGate | None, action: Callable[[], _SignalResult], *, skipped: _SignalResult
) -> _SignalResult:
    return action() if gate is None else gate.run(action, skipped=skipped)


@dataclass(frozen=True)
class _GroupWitnesses:
    """Identity witnesses plus whether the group scan had an unreadable gap."""

    members: tuple[tuple[int, float], ...]
    group_anchor: bool = False
    # The handle whose liveness is the anchor's entire justification. Carried
    # so the claim can be re-checked when the anchor is USED, which is a
    # different moment from when it was captured: a leader that was live at
    # capture can be gone by the time something asks to signal the group, and
    # that is exactly when the PGID becomes free to reissue. Only set when
    # ``group_anchor`` is true; nothing else consults it.
    leader: Any = None

    def __iter__(self):
        return iter(self.members)

    def __len__(self) -> int:
        return len(self.members)

    def __bool__(self) -> bool:
        return bool(self.members)

    def __eq__(self, other: object) -> bool:
        if isinstance(other, _GroupWitnesses):
            return (self.members, self.group_anchor) == (other.members, other.group_anchor)
        if isinstance(other, tuple):
            return self.members == other
        return NotImplemented


def _marker_matches(value: str | None, expected: str) -> bool:
    """Whether a process disclosed the marker assigned to this spawn."""
    return isinstance(value, str) and secrets.compare_digest(value, expected)


# A configured command can run its own LionAGI. Keep the parent's store selection
# and migration opt-in out of that command's inherited environment.
STATE_DB_URL_ENV = "LIONAGI_STATE_DB_URL"
_STATE_STORE_ENV_NAMES = frozenset({STATE_DB_URL_ENV, "LIONAGI_STATE_AUTO_MIGRATE"})


def _pop_state_store_settings(env: dict[str, str]) -> dict[str, str]:
    """Remove and return state settings so a launch can keep their values in its log redactor."""
    names = [name for name in env if name.upper() in _STATE_STORE_ENV_NAMES]
    return {name: env.pop(name) for name in names}


def env_without_state_store_settings(env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Copy the environment without LIONAGI_STATE_DB_URL or LIONAGI_STATE_AUTO_MIGRATE in any case."""
    child = dict(os.environ if env is None else env)
    _pop_state_store_settings(child)
    return child


def env_without_state_db_url(env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Compatibility spelling for env_without_state_store_settings."""
    return env_without_state_store_settings(env)


def prepare_process_group_env(
    env: Mapping[str, str] | None = None,
) -> tuple[dict[str, str], str]:
    """Return a child environment carrying a fresh, private spawn marker."""
    marker = secrets.token_urlsafe(32)
    prepared = dict(os.environ if env is None else env)
    prepared[_PROCESS_GROUP_MARKER] = marker
    return prepared, marker


def _settle(future: asyncio.Future) -> None:
    if not future.done():
        future.set_result(None)


# How long a cancelled start is given to see its child exit before it is cancelled again.
_ABANDONED_START_GRACE = 1.0


def _close_unclaimed_start(create: asyncio.Future) -> None:
    """Close the pipes of a child whose start finished after its caller had gone."""
    if create.cancelled() or create.exception() is not None:
        return
    transport = getattr(create.result(), "_transport", None)
    if transport is not None:
        transport.close()


async def _abandon_start(create: asyncio.Future) -> None:
    """Cancel a ``create_subprocess_exec`` task so that it ends whatever its pipes are doing.

    A cancelled start kills its child and waits for the exit. In Python 3.11 and 3.12 that wait
    is woken only once every pipe has been connected and then closed. A closing loop also cancels
    the task connecting the pipes, so the wait never ends and the loop never closes.
    The second cancel ends the wait; the child has been killed by then.
    """
    create.add_done_callback(_close_unclaimed_start)
    if create.done():
        return
    create.cancel()
    try:
        await asyncio.wait({create}, timeout=_ABANDONED_START_GRACE)
    finally:
        create.cancel()


# Run by path, in isolated mode, by the interpreter running this process; see GroupLaunch.
_GROUP_LAUNCHER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_group_launcher.py")
# How the synchronous wait watches the status pipe: poll where the platform has it, since one
# descriptor needs nothing more and select() refuses a descriptor above FD_SETSIZE.
_EXEC_REPORT_SELECTOR = getattr(selectors, "PollSelector", selectors.SelectSelector)


class GroupLaunch:
    """The command line and pipes that start a command through the group launcher.

    A child started in a session of its own can exit and leave a descendant in its group, and
    teardown signals that group only on evidence that its number is still this spawn's: once
    the leader is reaped, a member whose environment carries the spawn marker. macOS discloses
    no environment for a platform binary such as ``/bin/sleep``, so a group left holding only
    such a descendant has no such member, nothing is signalled and the descendant outlives the
    teardown.

    Spawned as :attr:`argv` with ``start_new_session=True`` and ``pass_fds=pass_fds``, the
    launcher forks a sentinel into the new group and then execs the command in its own pid. The
    pid the spawn returns is the command's, with the command's start time and exit status, and
    the command holds none of the launcher's pipes. The sentinel inherits the environment, so it is a member
    teardown can read for as long as the group lives, and a group whose other members are all
    platform binaries is still ended, the sentinel with it. The sentinel also ends by itself once
    the lifeline's write end, held here, is closed: by :meth:`close`, or by this process ending.

    The launcher holds its exec until :meth:`exec_error` or :meth:`wait_exec_error` is called,
    which a spawner does only after binding the leader (:func:`observe_process_group_leader`).
    Until then the pid is the launcher's, whose environment carries the spawn marker (and reads
    unless ``sys.executable`` is a platform binary, below), so a command that exits at once is
    never collected before it is bound. A launch closed before either is called ends its
    launcher and its group with the command never run. The release itself cannot end this
    process by SIGPIPE, whatever became of the launcher (:meth:`started`).

    Where ``sys.executable`` is itself a platform binary the sentinel's environment does not
    read either. Teardown then closes the lifeline itself and gives the sentinel a moment to
    leave before it reads the group, so the group is judged as it was without one.
    """

    def __init__(self, command: Sequence[str], *, executable: str | None = None) -> None:
        """*executable*, when given, is the file exec'd with *command* as its argv, as
        ``subprocess`` does with ``executable=``. An empty string is exec'd as given and fails
        as it does there; only ``None`` means the command's first word."""
        self._fds: dict[str, int] = {}
        self._program = executable if executable is not None else (command[0] if command else "")
        try:
            self._fds["lifeline_end"], self._fds["lifeline"] = os.pipe()
            self._fds["status"], self._fds["status_end"] = os.pipe()
            self._fds["go_end"], self._fds["go"] = os.pipe()
        except BaseException:
            self.close()
            raise
        self.pass_fds = (self._fds["lifeline_end"], self._fds["status_end"], self._fds["go_end"])
        self.argv = [
            sys.executable,
            "-I",
            _GROUP_LAUNCHER,
            *(str(fd) for fd in self.pass_fds),
            *(("--executable", executable) if executable is not None else ()),
            "--",
            *command,
        ]

    async def spawn(
        self,
        *,
        on_created: Callable[[asyncio.subprocess.Process], None] | None = None,
        **kwargs: Any,
    ) -> asyncio.subprocess.Process:
        """Start the launcher on the running loop, with *kwargs* as
        ``asyncio.create_subprocess_exec`` takes them, and do what :meth:`started` does.

        The child carries this launch until :func:`_close_group_launch`. *on_created* is called
        with it in the step the start returns it, before this call resumes, so an owner that
        unwinds between the two can already end it.

        A start that fails or is cancelled closes this launch before anything else, so the
        launcher ends with its sentinel and the command is never run. It then returns within
        about a second, also while the event loop is closing.
        """

        async def _create() -> asyncio.subprocess.Process:
            proc = await asyncio.create_subprocess_exec(
                *self.argv, pass_fds=self.pass_fds, **kwargs
            )
            self.started()
            proc._lionagi_group_launch = self
            if on_created is not None:
                on_created(proc)
            return proc

        create = asyncio.ensure_future(_create())
        try:
            return await shield_quietly(create)
        except BaseException:
            self.close()
            await _abandon_start(create)
            raise

    def started(self) -> None:
        """Close this process's copies of the ends the launcher was handed, all but the read end
        of the release pipe. That one is held here until the release, so the pipe always has a
        reader and the release write cannot raise SIGPIPE in this process, which ends a process
        that keeps the signal's default action, as the ``li`` command does."""
        self._close("lifeline_end", "status_end")

    def _release(self) -> None:
        """Let the launcher exec the command. A launcher that is gone leaves the byte unread in
        the pipe and is not an error here: the status pipe says what happened to it."""
        fd = self._fds.pop("go", None)
        if fd is None:
            return
        try:
            with contextlib.suppress(OSError):
                os.write(fd, b"1")
        finally:
            with contextlib.suppress(OSError):
                os.close(fd)
            self._close("go_end")

    async def exec_error(self) -> OSError | None:
        """Let the launcher exec the command, then wait until it has: the error that stopped it,
        or None. Call after the leader is bound; see the class.

        A failed exec is reported as ``subprocess`` reports one, an :class:`OSError` with the
        errno and the program; the launcher has then ended its group. Call after
        :meth:`started`, which leaves the launcher holding the only write end.
        """
        self._release()
        fd = self._fds.get("status")
        if fd is None:
            return None
        loop = asyncio.get_running_loop()
        data = b""
        try:
            os.set_blocking(fd, False)
            while True:
                try:
                    chunk = os.read(fd, 64)
                except BlockingIOError:
                    ready = loop.create_future()
                    loop.add_reader(fd, _settle, ready)
                    try:
                        await ready
                    finally:
                        loop.remove_reader(fd)
                    continue
                if not chunk:
                    break
                data += chunk
        finally:
            self._close("status")
        return self._status_error(data)

    def wait_exec_error(self, timeout: float | None = None) -> OSError | None:
        """The answer of :meth:`exec_error`, waited for in this thread, for a caller with no
        event loop. The launcher reaches its exec within one interpreter start.

        *timeout* bounds the wait, in seconds. When it passes first, :class:`TimeoutError` is
        raised with the status pipe closed; the launcher may still be running, and ending it,
        its group and its pipes is the caller's.
        """
        self._release()
        fd = self._fds.get("status")
        if fd is None:
            return None
        deadline = None if timeout is None else time.monotonic() + timeout
        data = b""
        try:
            with _EXEC_REPORT_SELECTOR() as selector:
                selector.register(fd, selectors.EVENT_READ)
                while True:
                    wait = None if deadline is None else max(0.0, deadline - time.monotonic())
                    if not selector.select(wait):
                        if deadline is not None and time.monotonic() >= deadline:
                            raise TimeoutError(f"no exec report within {timeout} s")
                        continue
                    chunk = os.read(fd, 64)
                    if not chunk:
                        break
                    data += chunk
        finally:
            self._close("status")
        return self._status_error(data)

    def _status_error(self, data: bytes) -> OSError | None:
        if not data:
            return None
        try:
            number = int(data)
        except ValueError:
            number = errno.EINVAL
        return OSError(number, os.strerror(number), self._program)

    def close(self) -> None:
        """Close every end still open here, the lifeline with them. Safe to call again."""
        self._close(*self._fds)

    def _close(self, *names: str) -> None:
        for name in names:
            fd = self._fds.pop(name, None)
            if fd is not None:
                with contextlib.suppress(OSError):
                    os.close(fd)

    def __del__(self) -> None:
        with contextlib.suppress(Exception):
            self.close()


def _select_raw_create_time_reader():
    """Choose, once, how to read a psutil ``Process``'s unadjusted start time.

    psutil >= 7.1 adjusts ``Process.create_time()`` on macOS by ``INIT_BOOT_TIME
    - boot_time()`` (``psutil._psosx.adjust_proc_create_time``), where
    ``INIT_BOOT_TIME`` is frozen at psutil's own import time. ``kern.boottime``
    moves under NTP clock slew, so that offset grows while a process runs: a
    value recorded at spawn stops matching a value read later for the SAME live
    process, and two different processes started at different times read as
    the same age apart rather than their real one. Passing ``monotonic=True``
    skips the adjustment, but the *public* ``Process.create_time()`` does not
    forward that keyword in any released psutil version — only the internal
    per-platform implementation accepts it. psutil's own PID-reuse detection
    (``Process._get_ident``) reaches that implementation directly
    (``self._proc.create_time(monotonic=True)``) for exactly this reason, so
    this does the same, falling back to the adjusted public call only if
    neither path is available.

    That skip is taken ONLY on a platform that actually applies the adjustment,
    because ``monotonic=True`` does not mean the same thing everywhere. On Linux
    (``psutil._pslinux``) ``create_time()`` is the process's ``starttime`` in
    jiffies plus ``boot_time()``, and ``monotonic`` merely omits that addition,
    yielding SECONDS SINCE BOOT rather than seconds since the epoch. Recording
    that would silently change what every stored ``pid_create_time`` means: live
    processes would stop matching their own stored records, a reused pid at a
    similar uptime after a reboot would start matching a stranger, and
    ``datetime.fromtimestamp`` would date a daemon to 1970.

    The plain epoch call is not stable on Linux either. ``boot_time()`` re-reads
    ``btime`` from ``/proc/stat`` on every call, and the kernel derives that
    whole-second value from the wall clock minus uptime, so a clock step or a
    slew across a second boundary moves it. The same live process then reads a
    second apart between its spawn record and a later check, far outside
    :data:`CREATE_TIME_TOLERANCE`. So on Linux the reader adds a boot time read
    ONCE per interpreter to the fixed boot-relative start: the value stays in
    seconds since the epoch, and every read of one process in this interpreter
    is equal. Two interpreters can still disagree by the drift between their
    first reads, as the plain call always could. A handle whose backend is not
    psutil's own Linux process keeps the public call, since nothing says its
    ``monotonic`` answer counts from boot.

    The adjustment is the thing being avoided there, so its presence is what
    selects that reader: ``adjust_proc_create_time`` exists only on the backends
    that apply it (macOS, and NetBSD inside psutil's BSD backend). Any other
    platform keeps the plain public call.
    """
    import inspect

    import psutil

    if getattr(psutil, "LINUX", False):
        try:
            platform_process = psutil._psplatform.Process
            if "monotonic" in inspect.signature(platform_process.create_time).parameters:
                boot = float(psutil._psplatform.boot_time())

                def read_linux(proc):
                    # Only psutil's own Linux backend counts from boot; any other
                    # handle (a stand-in, an adapter) answers in epoch seconds.
                    backend = getattr(proc, "_proc", None)
                    if isinstance(backend, platform_process):
                        return backend.create_time(monotonic=True) + boot
                    return proc.create_time()

                return read_linux
        except (TypeError, ValueError, AttributeError, OSError, RuntimeError):
            pass
        return lambda proc: proc.create_time()

    if not hasattr(psutil._psplatform, "adjust_proc_create_time"):
        return lambda proc: proc.create_time()

    try:
        if "monotonic" in inspect.signature(psutil.Process.create_time).parameters:
            return lambda proc: proc.create_time(monotonic=True)
    except (TypeError, ValueError):
        pass

    try:
        platform_process = psutil._psplatform.Process
        if "monotonic" in inspect.signature(platform_process.create_time).parameters:
            return lambda proc: proc._proc.create_time(monotonic=True)
    except (TypeError, ValueError, AttributeError):
        pass

    return lambda proc: proc.create_time()


_read_raw_create_time = None


def raw_create_time(proc) -> float:
    """The kernel-reported start time of *proc*, unadjusted for clock slew.

    Use this everywhere a start time is recorded or compared for process
    identity; see :func:`_select_raw_create_time_reader` for why the plain
    ``proc.create_time()`` is not comparable across processes or over time.

    The reader is selected on the first read rather than at import, so that
    importing this module — which the package does eagerly, on many paths that
    never read a start time — does not pay for importing psutil and inspecting
    two signatures.
    """
    global _read_raw_create_time

    if _read_raw_create_time is None:
        _read_raw_create_time = _select_raw_create_time_reader()
    return _read_raw_create_time(proc)


def current_pid_markers() -> dict[str, Any]:
    """Host-scoped process identity for liveness and kill verification."""
    import psutil

    return {
        "pid": os.getpid(),
        "pid_create_time": raw_create_time(psutil.Process(os.getpid())),
        "pid_host": socket.gethostname(),
        "pid_boot_time": psutil.boot_time(),
        "process_identity_mode": "local",
    }


def process_create_time(pid: int) -> tuple[str, float | None]:
    """When the process at *pid* started: ``("found", t)``, ``("gone", None)``
    or ``("unknown", None)``.

    "unknown" means the probe errored — the process may still be there — never
    read it as death or license to signal. A zombie is "gone": it has exited but
    holds its pid until reaped, so it can't be a recycled pid meanwhile.
    """
    import psutil

    try:
        proc = psutil.Process(pid)
        if proc.status() == psutil.STATUS_ZOMBIE:
            return "gone", None
        return "found", raw_create_time(proc)
    except psutil.NoSuchProcess:
        return "gone", None
    except (psutil.Error, OSError):
        return "unknown", None


def start_time_matches(observed: float, recorded: float) -> bool:
    """Whether a start time read now is the one recorded for this run at spawn.

    Only for a recorded value against a live one; two live reads of the same
    process must compare exactly equal.
    """
    return abs(observed - recorded) <= CREATE_TIME_TOLERANCE


def process_marker(pid: int, marker_var: str) -> tuple[str, str | None]:
    """The marker *marker_var* carried in the environment of the process at *pid*.

    ``("found", value_or_None)`` when the environment was read, ``("unknown",
    None)`` on a failed probe. A None value must never be read as "this process
    lacks the marker" — macOS returns an empty environment without raising for a
    protected system binary, so a declined disclosure and a genuinely absent
    marker are indistinguishable; absence of a marker may withhold ownership but
    can never assert a group is NOT a given run's.
    """
    import psutil

    try:
        return "found", psutil.Process(pid).environ().get(marker_var)
    except (psutil.Error, OSError, UnicodeDecodeError):
        return "unknown", None


def pinned_member(
    pid: int, pgid: int, *, marker_var: str
) -> tuple[str, tuple[int, float, str | None, bool] | None]:
    """Everything *pid* has to say as a member of *pgid*, read as one observation.

    ``("found", (pid, create_time, marker, marker_read))`` when a single process
    answered all of it, ``("gone", None)`` when the pid holds no live member of
    this group, and ``("unknown", None)`` when the reads could not be tied to one
    process. Bracketed by a start-time re-read to rule out pid reuse mid-read;
    see docs/internals/ln-primitives.md#process-group-identity for why.
    """
    state, created = process_create_time(pid)
    if state == "gone":
        return "gone", None
    if state != "found" or created is None:
        return "unknown", None
    try:
        in_group = os.getpgid(pid) == pgid
    except ProcessLookupError:
        return "gone", None
    except OSError:
        return "unknown", None
    marker_state, marker = process_marker(pid, marker_var)
    again, created_again = process_create_time(pid)
    if again == "gone":
        return "gone", None
    if again != "found" or created_again != created:
        return "unknown", None
    if not in_group:
        return "gone", None
    return "found", (pid, created, marker, marker_state == "found")


def observe_process_group_leader(pid: Any, *, expected_marker: str) -> float | None:
    """Bind a new session leader to a marker injected before its spawn.

    Start time alone cannot distinguish a child reaped before the first probe
    from a stranger that already reused its pid. The private marker supplies
    that pre-spawn fact, and a marker that is read and differs is no authority.

    macOS discloses no environment for a protected system binary such as
    ``/bin/sh`` or ``/usr/bin/make``, so a leader of that kind never shows its
    marker. Such a leader is bound by parentage instead: it must be a child of
    this process, read inside the same start-time bracket. A child's pid cannot
    be handed to another process until the child is reaped, so the pid still
    names the spawn unless the child was collected by something other than its
    spawner and the pid reissued to another child of this process before this
    call. That needs the pid space to wrap within that interval.

    A leader that has already exited by this call shows no environment either,
    and its group can no longer be read. While it is still uncollected its pid
    is held, so an exited child of this process with a stable start time is
    bound the same way; the caller spawned it as a session leader, so its pid
    names the group.
    """
    if (
        type(pid) is not int
        or pid <= 1
        or not isinstance(expected_marker, str)
        or not expected_marker
        or not hasattr(os, "getpgid")
    ):
        return None
    state, member = pinned_member(pid, pid, marker_var=_PROCESS_GROUP_MARKER)
    if state != "found" or member is None:
        return _exited_child_created(pid)
    _, created, marker, marker_read = member
    if marker_read and marker is not None:
        if isinstance(marker, str) and secrets.compare_digest(marker, expected_marker):
            return created
        return None
    return created if _is_this_process_child(pid, created) else None


_EXITING_CHILD_WAIT_SECONDS = 0.1


def _exited_child_created(pid: int) -> float | None:
    """Start time of *pid* when it is an exited, uncollected child of this process.

    macOS reports an exiting process as idle, with its group no longer readable,
    before it becomes a zombie; a child of this process seen in that state is
    given a short, bounded wait to finish exiting. A child in any other state is
    refused at once, without waiting.
    """
    import psutil

    deadline = time.monotonic() + _EXITING_CHILD_WAIT_SECONDS
    while True:
        state, created = _recorded_process_create_time(pid)
        try:
            parent = psutil.Process(pid).ppid()
        except (psutil.Error, OSError):
            return None
        if parent != os.getpid():
            return None
        if state == "zombie" and created is not None:
            break
        if state != "found" or time.monotonic() >= deadline:
            return None
        try:
            exiting = psutil.Process(pid).status() == psutil.STATUS_IDLE
        except (psutil.Error, OSError):
            return None
        if not exiting:
            return None
        time.sleep(0.001)
    again, created_again = _recorded_process_create_time(pid, expected_created=created)
    return created if again == "zombie" and created_again == created else None


def _is_this_process_child(pid: int, created: float) -> bool:
    """Whether the process at *pid*, started at *created*, is a child of this process."""
    import psutil

    try:
        parent = psutil.Process(pid).ppid()
    except (psutil.Error, OSError):
        return False
    if parent != os.getpid():
        return False
    state, created_again = process_create_time(pid)
    return state == "found" and created_again == created


def live_group_members(
    pgid: int, *, marker_var: str
) -> tuple[list[tuple[int, float, str | None, bool]], bool]:
    """Live members of process group *pgid*, and whether the scan was complete.

    Returns ``(members, complete)`` where each member is ``(pid, create_time,
    marker, marker_read)`` from :func:`pinned_member`. ``complete`` is False
    when a process's group/identity couldn't be read (the group may hold an
    unseen member) rather than silently dropping it; zombies are excluded, but
    a member whose marker alone couldn't be read still counts as seen.
    """
    import psutil

    members: list[tuple[int, float, str | None, bool]] = []
    complete = True
    try:
        pids = psutil.pids()
    except (psutil.Error, OSError):
        return [], False

    for pid in pids:
        if pid <= 1:
            continue
        try:
            if os.getpgid(pid) != pgid:
                continue
        except ProcessLookupError:
            continue
        except OSError:
            complete = False
            continue
        state, member = pinned_member(pid, pgid, marker_var=marker_var)
        if state == "found" and member is not None:
            members.append(member)
        elif state == "unknown":
            complete = False
    return members, complete


def _pinned_group_identity(pid: int, pgid: int) -> tuple[str, tuple[int, float] | None]:
    """Pin *pid* to one start time while proving membership in *pgid*."""
    state, created = process_create_time(pid)
    if state == "gone":
        return "gone", None
    if state != "found" or created is None:
        return "unknown", None
    try:
        in_group = os.getpgid(pid) == pgid
    except ProcessLookupError:
        return "gone", None
    except OSError:
        return "unknown", None
    again, created_again = process_create_time(pid)
    if again == "gone":
        return "gone", None
    if again != "found" or created_again != created:
        return "unknown", None
    if not in_group:
        return "gone", None
    return "found", (pid, created)


def _group_member_identities(
    pgid: int,
) -> tuple[list[tuple[int, float]], bool]:
    """Start-time-pinned identities currently in *pgid*, plus scan completeness."""
    import psutil

    members: list[tuple[int, float]] = []
    complete = True
    try:
        pids = psutil.pids()
    except (psutil.Error, OSError):
        return [], False

    for pid in pids:
        if pid <= 1:
            continue
        state, member = _pinned_group_identity(pid, pgid)
        if state == "found" and member is not None:
            members.append(member)
        elif state == "unknown":
            complete = False
    return members, complete


def group_member_pids(pgid: int) -> tuple[list[int], bool]:
    """Pids currently in group *pgid*, and whether the scan was complete.

    The marker-free membership read, for a caller asking only whether a group
    is empty. Not a cheaper :func:`live_group_members` with a field dropped —
    see docs/internals/ln-primitives.md#process-group-identity for why the
    marker has to be read inside the same bracket. An incomplete scan is never
    reported as emptiness.
    """
    members, complete = _group_member_identities(pgid)
    return [pid for pid, _ in members], complete


@dataclass(frozen=True)
class _RecordedWorkerIdentity:
    """The immutable local process identity recorded for one worker spawn."""

    pid: int
    pgid: int
    pid_create_time: float
    pid_host: str
    pid_boot_time: float
    process_identity_mode: str


@dataclass(frozen=True)
class _RecordedGroupWitness:
    """Member identities captured while the recorded leader bracketed the read."""

    identity: _RecordedWorkerIdentity
    leader: tuple[int, float]
    members: tuple[tuple[int, float], ...]


@dataclass(frozen=True)
class _RecordedGroupRefusal:
    """Why recorded evidence did not establish authority over a worker group."""

    reason: Literal[
        "identity_mismatch",
        "identity_unverifiable",
        "host_mismatch",
        "boot_mismatch",
        "foreign_mode",
        "leader_not_live",
        "unsafe_group",
        "unsupported_platform",
    ]


def _finite_process_time(value: Any) -> bool:
    if type(value) not in (int, float):
        return False
    try:
        return math.isfinite(value)
    except (OverflowError, ValueError):
        return False


# psutil's live process states across the supported POSIX backends. Some,
# including ``wake-kill`` and ``suspended``, are not exported at psutil's
# top level in every release. Unknown or dead states cannot authorize a signal.
_RECORDED_LIVE_PROCESS_STATUSES = frozenset(
    {
        "running",
        "sleeping",
        "disk-sleep",
        "stopped",
        "tracing-stop",
        "wake-kill",
        "waking",
        "idle",
        "parked",
        "locked",
        "waiting",
        "suspended",
    }
)


def _recorded_process_create_time(
    pid: int, *, expected_created: float | None = None
) -> tuple[Literal["found", "gone", "zombie", "mismatch", "unknown"], float | None]:
    """Read a recorded PID without discarding a zombie's birth identity.

    The general-purpose ``process_create_time`` intentionally considers a
    zombie gone. This narrower reader must first compare any readable birth:
    a recycled PID remains a mismatch even when its new holder has exited.
    """
    import psutil

    try:
        proc = psutil.Process(pid)
    except psutil.ZombieProcess:
        # ZombieProcess is a NoSuchProcess subclass, but still owns the PID.
        return "unknown", None
    except psutil.NoSuchProcess:
        return "gone", None
    except Exception:
        return "unknown", None

    try:
        created = raw_create_time(proc)
        if not _finite_process_time(created):
            return "unknown", None
        if expected_created is not None and not start_time_matches(created, expected_created):
            return "mismatch", created
        status = proc.status()
        if status != psutil.STATUS_ZOMBIE:
            if status in _RECORDED_LIVE_PROCESS_STATUSES:
                return "found", created
            return "unknown", None

        # Linux caches a process handle's create time, so a new handle is
        # required to catch PID reuse while bracketing the zombie observation.
        again = psutil.Process(pid)
        created_again = raw_create_time(again)
        if not _finite_process_time(created_again):
            return "unknown", None
        if created_again != created:
            return "mismatch", created_again
        if again.status() != psutil.STATUS_ZOMBIE:
            return "unknown", None
        return "zombie", created
    except Exception:
        # Once an observation began, a reaped or unreadable zombie cannot be
        # upgraded into proof that its recorded identity was the one seen.
        return "unknown", None


def _recorded_group_refusal(
    identity: _RecordedWorkerIdentity,
) -> _RecordedGroupRefusal | None:
    """Validate recorded fields and the platform without looking up a process."""
    if not isinstance(identity, _RecordedWorkerIdentity):
        return _RecordedGroupRefusal("identity_unverifiable")
    if (
        type(identity.pid) is not int
        or type(identity.pgid) is not int
        or identity.pid <= 1
        or identity.pgid != identity.pid
    ):
        return _RecordedGroupRefusal("unsafe_group")
    if not all(hasattr(os, name) for name in ("killpg", "getpgid", "getpgrp")):
        return _RecordedGroupRefusal("unsupported_platform")
    if (
        not _finite_process_time(identity.pid_create_time)
        or not _finite_process_time(identity.pid_boot_time)
        or not isinstance(identity.pid_host, str)
        or not identity.pid_host.strip()
    ):
        return _RecordedGroupRefusal("identity_unverifiable")
    if (
        not isinstance(identity.process_identity_mode, str)
        or identity.process_identity_mode != "local"
    ):
        return _RecordedGroupRefusal("foreign_mode")
    try:
        own_group = os.getpgrp()
    except Exception:
        return _RecordedGroupRefusal("identity_unverifiable")
    if type(own_group) is not int:
        return _RecordedGroupRefusal("identity_unverifiable")
    if identity.pgid == own_group:
        return _RecordedGroupRefusal("unsafe_group")
    return None


def _read_recorded_group_member(
    pid: int, pgid: int, *, expected_created: float | None = None
) -> tuple[Literal["found", "missing", "mismatch", "unreadable"], tuple[int, float] | None]:
    """Bracket one group-membership read by two exact live birth-time reads."""
    try:
        state, created = _recorded_process_create_time(pid, expected_created=expected_created)
        if state == "gone":
            return "missing", None
        if state == "mismatch":
            return "mismatch", None
        if state == "zombie":
            if not _finite_process_time(created):
                return "unreadable", None
            if expected_created is not None and not start_time_matches(created, expected_created):
                return "mismatch", None
            return "missing", None
        if state != "found" or not _finite_process_time(created):
            return "unreadable", None
        if expected_created is not None and not start_time_matches(created, expected_created):
            return "mismatch", None
        try:
            group = os.getpgid(pid)
        except ProcessLookupError:
            return "missing", None
        if type(group) is not int:
            return "unreadable", None
        again, created_again = _recorded_process_create_time(pid, expected_created=expected_created)
    except Exception:
        return "unreadable", None
    if again == "gone":
        return "missing", None
    if again == "mismatch":
        return "mismatch", None
    if again == "zombie":
        if not _finite_process_time(created_again):
            return "unreadable", None
        if created_again != created:
            return "mismatch", None
        return "missing", None
    if again != "found" or not _finite_process_time(created_again):
        return "unreadable", None
    if created_again != created or group != pgid:
        return "mismatch", None
    return "found", (pid, created)


def _admit_recorded_worker_group(
    identity: _RecordedWorkerIdentity, *, boot_time_tolerance: float
) -> _RecordedGroupWitness | _RecordedGroupRefusal:
    """Freeze members between two identical observations of the recorded live leader."""
    refusal = _recorded_group_refusal(identity)
    if refusal is not None:
        return refusal
    if not _finite_process_time(boot_time_tolerance) or boot_time_tolerance < 0:
        return _RecordedGroupRefusal("identity_unverifiable")

    import psutil

    try:
        host = socket.gethostname()
        boot = psutil.boot_time()
    except Exception:
        return _RecordedGroupRefusal("identity_unverifiable")
    if not isinstance(host, str) or not host.strip() or not _finite_process_time(boot):
        return _RecordedGroupRefusal("identity_unverifiable")
    if identity.pid_host != host:
        return _RecordedGroupRefusal("host_mismatch")
    if abs(identity.pid_boot_time - boot) > boot_time_tolerance:
        return _RecordedGroupRefusal("boot_mismatch")

    state, leader = _read_recorded_group_member(
        identity.pid, identity.pgid, expected_created=identity.pid_create_time
    )
    if state == "missing":
        return _RecordedGroupRefusal("leader_not_live")
    if state == "mismatch":
        return _RecordedGroupRefusal("identity_mismatch")
    if state != "found" or leader is None:
        return _RecordedGroupRefusal("identity_unverifiable")
    try:
        members, _complete = _group_member_identities(identity.pgid)
    except Exception:
        members = []
    again, leader_again = _read_recorded_group_member(
        identity.pid, identity.pgid, expected_created=identity.pid_create_time
    )
    if again == "missing":
        return _RecordedGroupRefusal("leader_not_live")
    if again == "mismatch":
        return _RecordedGroupRefusal("identity_mismatch")
    if again != "found" or leader_again is None:
        return _RecordedGroupRefusal("identity_unverifiable")
    if leader_again != leader:
        return _RecordedGroupRefusal("identity_mismatch")

    # An incomplete census withholds unknown members, not the identities it pinned.
    # Even when enumeration fails entirely, the two live leader reads remain evidence.
    return _RecordedGroupWitness(identity, leader, tuple(sorted({leader, *members})))


def _recorded_worker_group_matches(
    witness: _RecordedGroupWitness,
) -> Literal["matches", "missing", "unreadable"]:
    """Re-read frozen members only; no new census or numeric liveness grants authority."""
    if not isinstance(witness, _RecordedGroupWitness):
        return "unreadable"
    if _recorded_group_refusal(witness.identity) is not None:
        return "unreadable"
    unreadable = False
    for expected in witness.members:
        state, member = _read_recorded_group_member(
            expected[0], witness.identity.pgid, expected_created=expected[1]
        )
        if state == "found" and member == expected:
            return "matches"
        if state == "unreadable":
            unreadable = True
    return "unreadable" if unreadable else "missing"


def _recorded_worker_group_state(
    identity: _RecordedWorkerIdentity,
) -> Literal["empty", "present", "unreadable"]:
    """Read kernel absence after admission has established runtime compatibility.

    Call only after admission returned a witness or ``leader_not_live``: those
    outcomes follow successful host, boot and mode checks. Other refusals forbid
    settlement. This probe does not invent a boot-time tolerance or re-admit a group.
    A live mismatched birth time is unreadable, never evidence that the group ended.
    """
    if _recorded_group_refusal(identity) is not None:
        return "unreadable"
    try:
        state, created = _recorded_process_create_time(
            identity.pid, expected_created=identity.pid_create_time
        )
    except Exception:
        return "unreadable"
    if state in ("found", "zombie"):
        if not _finite_process_time(created) or not start_time_matches(
            created, identity.pid_create_time
        ):
            return "unreadable"
        if state == "found":
            return "present"
    elif state != "gone":
        return "unreadable"
    try:
        os.killpg(identity.pgid, 0)
    except ProcessLookupError:
        return "empty"
    except Exception:
        return "unreadable"
    return "present"


def _child_is_reaped(proc: Any) -> bool:
    """Whether a subprocess-shaped handle has recorded a terminal return code."""
    return isinstance(getattr(proc, "returncode", None), int)


def _capture_group_witnesses(
    proc: Any,
    pgid: int,
    *,
    expected_leader_created: float | None = None,
) -> tuple[tuple[int, float], ...]:
    """Capture group members while *proc* proves this is still its group.

    The leader brackets the process-table scan. If it disappears, changes
    identity, or leaves the group during that window, none of the scan can be
    tied to the child and no witness is returned.
    """
    pid = getattr(proc, "pid", None)
    if not isinstance(pid, int) or pid != pgid:
        return ()
    if _child_is_reaped(proc):
        return ()
    state, leader = _pinned_group_identity(pid, pgid)
    if state != "found" or leader is None:
        return ()
    if expected_leader_created is not None and not start_time_matches(
        leader[1], expected_leader_created
    ):
        return ()
    members, complete = _group_member_identities(pgid)
    if _child_is_reaped(proc):
        return ()
    again, leader_again = _pinned_group_identity(pid, pgid)
    if again != "found" or leader_again != leader:
        return ()
    return _GroupWitnesses(
        tuple(sorted({leader, *members})),
        group_anchor=not complete,
    )


def _group_has_witness(pgid: int, witnesses: tuple[tuple[int, float], ...]) -> bool:
    """Whether a member captured before signalling still pins *pgid*."""
    for pid, created in witnesses:
        state, member = _pinned_group_identity(pid, pgid)
        if state == "found" and member == (pid, created):
            return True
    return False


def capture_group_witnesses(
    proc: Any,
    *,
    expected_leader_created: float,
    expected_marker: str | None = None,
) -> tuple[tuple[int, float], ...]:
    """Freeze identities while the exact spawn-time leader still matches.

    The required ``expected_leader_created`` prevents a teardown-time caller
    from turning a recycled pid into fresh authority. Obtain it from
    :func:`observe_process_group_leader` after injecting the environment from
    :func:`prepare_process_group_env` before spawn. When ``expected_marker`` is
    supplied, a live descendant carrying that inherited marker can also pin the
    group after the leader has exited; the marker is what distinguishes that
    survivor from a later occupant of the numeric PGID.
    """
    pgid = _safe_pgid(proc)
    if pgid is None or not isinstance(expected_leader_created, (int, float)):
        return ()
    if isinstance(expected_marker, str) and expected_marker:
        members, _ = live_group_members(pgid, marker_var=_PROCESS_GROUP_MARKER)
        marked = [
            (pid, created)
            for pid, created, marker, marker_read in members
            if marker_read and _marker_matches(marker, expected_marker)
        ]
        if not marked:
            # Some Darwin environments deny a process-table listing even for
            # processes owned by this user. The verified spawn marker still
            # anchors the dedicated PGID; keep the leader identity as a
            # fallback witness and require a live group probe immediately
            # before signalling. A foreign or empty group therefore remains
            # outside this path.
            #
            # That argument holds only while the leader is still live, because
            # a live leader is what keeps the PGID from being handed out again.
            # Once it has been reaped the group can be empty and the number
            # reused, and the liveness probe would then answer for whoever
            # holds it now -- authorizing a SIGKILL against an unrelated group.
            # Nothing is left to witness ownership here, so claim nothing.
            # Checked again where the anchor is used, not only here. This test
            # settles whether an anchor may be MINTED; it cannot settle whether
            # one may be SPENT, because the leader can exit in between.
            if _child_is_reaped(proc):
                return ()
            return _GroupWitnesses(
                ((pgid, expected_leader_created),),
                group_anchor=True,
                leader=proc,
            )
        # While the leader is still live, its start time must also match the
        # spawn observation. After it has exited, the inherited marker on a
        # surviving group member is the remaining proof that this PGID is ours.
        if not _child_is_reaped(proc):
            leader = next(((pid, created) for pid, created in marked if pid == pgid), None)
            if leader is None:
                # The leader shows no marker: a protected system binary on macOS, or a
                # child that has exited and not been collected yet. While it runs, its
                # start time still binds it to the spawn observation. Once it has exited
                # it holds its pid uncollected, and the marked survivors are the proof,
                # as they are after it has been collected.
                state, created = process_create_time(pgid)
                if state == "found":
                    if created is None or not start_time_matches(created, expected_leader_created):
                        return ()
                    marked.append((pgid, created))
                elif state != "gone":
                    return ()
            elif not start_time_matches(leader[1], expected_leader_created):
                return ()
        return _GroupWitnesses(tuple(sorted(set(marked))))
    return _capture_group_witnesses(
        proc,
        pgid,
        expected_leader_created=expected_leader_created,
    )


def _signal_group_outcome(
    pgid: Any,
    witnesses: tuple[tuple[int, float], ...],
    sig: signal.Signals,
) -> Literal["sent", "missing", "denied", "unverifiable"]:
    """Signal only a witnessed group, distinguishing absence and refusal.

    The marker is checked where the witnesses are captured, so it is not taken
    again here: by this point the witness set either proves the group is ours,
    or there is nothing left that can prove it and nothing is signalled.
    """
    resolved = safe_pgid_value(pgid)
    if resolved is None or not witnesses:
        return "unverifiable"
    witnessed = _group_has_witness(resolved, witnesses)
    if not witnessed and getattr(witnesses, "group_anchor", False):
        # The live leader identity anchored this group when the scan turned out
        # to be unreadable. That anchor is worth something only for as long as
        # the leader is still live, because a live leader is the one thing
        # keeping the kernel from handing this PGID to somebody else. Once it
        # has been reaped the group can be empty and the number reissued, and a
        # liveness probe would then answer for whoever holds it now.
        #
        # So the anchor is re-checked HERE, at the moment it is spent. The
        # capture-time check cannot stand in for this one: an anchor exists
        # precisely to be used later, and "later" is when the leader exits.
        # Without this, killpg(pgid, 0) succeeding on a recycled PGID reads as
        # ownership and the SIGKILL below lands on an unrelated group.
        leader = getattr(witnesses, "leader", None)
        if leader is None or _child_is_reaped(leader):
            return "unverifiable"
        # Still ours by identity; a positive liveness probe is the remaining
        # requirement before using the numeric PGID.
        try:
            os.killpg(resolved, 0)
        except ProcessLookupError:
            return "missing"
        except PermissionError:
            return "denied"
        witnessed = True
    # A second liveness-probe escalation used to sit here, justified by process
    # enumeration being unavailable. It could not reach that case: witnesses
    # carrying group_anchor are handled above, and every other witness set was
    # built from an enumeration that succeeded. So it ran only when real,
    # marker-verified members had all stopped matching -- the group gone, its
    # PGID free to be reissued -- and turned a bare liveness probe on that
    # number into authority to SIGKILL whoever now holds it.
    if not witnessed:
        return "unverifiable"
    try:
        os.killpg(resolved, sig)
    except ProcessLookupError:
        return "missing"
    except PermissionError:
        return "denied"
    return "sent"


def signal_group_if_witnessed(
    pgid: Any,
    witnesses: tuple[tuple[int, float], ...],
    sig: signal.Signals,
) -> bool:
    """Signal a witnessed group, preserving the boolean caller contract."""
    try:
        return _signal_group_outcome(pgid, witnesses, sig) == "sent"
    except OSError:
        return False


def safe_pgid_value(pgid: Any) -> int | None:
    """The group id it is safe to signal, or None.

    Refuses pid<=1 (init, and the value a bad process double reports) and this
    process's own group, which is the difference between ending a child's group
    and ending the caller.
    """
    if not (hasattr(os, "killpg") and hasattr(os, "getpgrp") and isinstance(pgid, int)):
        return None
    if pgid <= 1:
        return None
    try:
        if pgid == os.getpgrp():
            return None
    except OSError:
        return None
    return pgid


def kill_group_now(pgid: Any) -> bool:
    """SIGKILL a process group, synchronously. Returns whether it was signalled.

    No await anywhere in here, which is the point: it is the backstop for paths
    whose graceful cleanup can itself be cancelled, and a backstop that can be
    interrupted is not one.
    """
    resolved = safe_pgid_value(pgid)
    if resolved is None:
        return False
    try:
        os.killpg(resolved, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        return False
    return True


def _safe_pgid(proc: Any) -> int | None:
    """Return the process-group id to signal, or None when unsafe."""
    pid = getattr(proc, "pid", None)
    # pid==1 is init/session leader (would SIGKILL the harness itself; also
    # catches MagicMock.pid==1) — never signal it or our own group.
    if not (hasattr(os, "killpg") and hasattr(os, "getpgrp") and isinstance(pid, int) and pid > 1):
        return None
    try:
        if pid == os.getpgrp():
            return None
    except OSError:
        return None
    return pid


_CHILD_SIGNALS = {"terminate": "SIGTERM", "kill": "SIGKILL"}
# The handles signalled by pid, bound once: a name patched later (a test that forbids
# process creation replaces ``subprocess.Popen``) leaves the check below working.
_PID_SIGNALLED_HANDLES = (subprocess.Popen, asyncio.subprocess.Process)


def _signal_child(
    proc: Any,
    action: Literal["terminate", "kill"],
    witnesses: tuple[tuple[int, float], ...] = (),
) -> None:
    """Terminate or kill the direct child without collecting its exit status.

    ``subprocess.Popen.send_signal`` polls the child before it signals, and
    asyncio's ``Process.terminate`` and ``kill`` go through it. A poll that
    finds the child already exited reaps it, so the event loop's child watcher
    then finds no status and reports 255 for a child that may have exited 0. A
    ``Popen`` or an asyncio ``Process`` is therefore signalled by pid with
    ``os.kill`` and never polled here, and only while the pid still names the
    child:

    - When *witnesses* record the child's start time, the process at the pid
      must still have that start time. Only the start time is read, never the
      process group, so a child that does not lead its own group is reached
      too. A zombie of the child reads as gone and is left alone: it
      has already exited, so a signal would change nothing. A probe that could
      not be read is not a mismatch and falls back to the guard below.
    - Otherwise the guard is that ``returncode`` is still None. A watcher that
      reaps on its own thread sets ``returncode`` a moment after it collects
      the status, and the pid is free in between. Signalling another process
      through it would need the kernel to issue that pid again within that
      moment; Linux and macOS issue pids in increasing order, so that takes a
      wrap of the whole pid space.

    Any other handle, and every handle on Windows, is signalled through its own
    ``terminate`` or ``kill`` as before.
    """
    if os.name == "nt" or not isinstance(proc, _PID_SIGNALLED_HANDLES):
        getattr(proc, action)()
        return
    if proc.returncode is not None:
        return
    pid = proc.pid
    recorded = next((created for member, created in witnesses if member == pid), None)
    if recorded is not None:
        state, created = process_create_time(pid)
        if state == "gone" or (state == "found" and created != recorded):
            return
    os.kill(pid, getattr(signal, _CHILD_SIGNALS[action]))


def terminate_process_group(
    proc: Any,
    *,
    grace: float | None = None,
    sig_first: signal.Signals = signal.SIGTERM,
    group_witnesses: tuple[tuple[int, float], ...] | None = None,
    expected_marker: str | None = None,
) -> None:
    """End a child and, with spawn-bound witnesses, its process group.

    Omitting ``group_witnesses`` deliberately withholds group-signal authority:
    a witness captured only at teardown cannot distinguish the original child
    from a process that has since reused its PID. ``grace=None`` sends SIGKILL
    immediately; see :func:`aterminate_process_group` for the escalate cycle.

    ``expected_marker`` is accepted for call-site compatibility and is not
    read. The marker is verified where the witnesses are captured, so by the
    time it reaches here the witness set either proves the group is ours or
    nothing does; re-checking a name at signal time would add no authority.
    """
    pgid = _safe_pgid(proc)
    witnesses = group_witnesses or ()
    if grace is None:
        # Signal group AND direct child: proc.kill() is normally a no-op (child is
        # in the killed group) but prevents orphaning it when killpg is unavailable.
        # The child's own signal does not depend on the group signal succeeding.
        try:
            if pgid is not None:
                signal_group_if_witnessed(pgid, witnesses, signal.SIGKILL)
        finally:
            with contextlib.suppress(ProcessLookupError, OSError):
                _signal_child(proc, "kill", witnesses)
        return
    # sig_first only; caller drives the wait + SIGKILL escalation.
    try:
        signal_group_if_witnessed(pgid, witnesses, sig_first)
    finally:
        with contextlib.suppress(ProcessLookupError):
            _signal_child(proc, "terminate", witnesses)


# How often the polls below re-read state. The first look is fast, so
# terminating a cooperative child still looks instant; the interval then backs
# off, so waiting out a child that is taking its time costs little.
_POLL_MIN_SECONDS = 0.0005
_POLL_MAX_SECONDS = 0.02


def _group_has_members(pgid: int) -> bool:
    """Whether any process may remain in the group. Signal 0 tests delivery only.

    Only ``ProcessLookupError`` is evidence of an empty group. Everything else is
    a probe that failed to answer, including the permission case where something
    is plainly there but not ours to signal. A failed probe reported as "empty"
    would end grace early and skip the forced kill, and that is the one direction
    this must not fail in: the caller asked for the group to be gone, so an
    unreadable answer keeps the grace wait rather than ending it early. This is
    never identity evidence and must not authorize a group-wide signal.
    """
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


async def _await_child_exit(proc: Any) -> None:
    """Wait for the child itself to exit, not for everything holding its pipes.

    ``proc.wait()`` cannot be used for this. On some interpreters it completes
    only once every inherited pipe has closed, so a descendant that escaped with
    the child's stderr decides when the wait returns: the caller trying to give
    up on a process ends up bounded by a process it never started, and by the
    time it looks, evidence it was about to report as missing has been resolved
    behind its back. ``returncode`` is set when the child is reaped, whatever
    still holds a pipe.

    Objects that do not model ``returncode`` as a subprocess does (None until
    exit, then an int) fall back to ``wait()``, which is the only thing they
    offer.
    """
    rc = getattr(proc, "returncode", object())
    if not (rc is None or isinstance(rc, int)):
        await proc.wait()
        return
    delay = _POLL_MIN_SECONDS
    while proc.returncode is None:
        await sleep(delay)
        delay = min(delay * 2, _POLL_MAX_SECONDS)


def _attach_prior_group_error(later: BaseException, earlier: Exception) -> None:
    """Retain an earlier group fault without overwriting or cycling a chain."""
    if later is earlier:
        return

    def graph(root: BaseException) -> set[int] | None:
        visited: set[int] = set()
        active: set[int] = set()
        pending = [(root, False)]
        group_type = getattr(builtins, "BaseExceptionGroup", ())
        try:
            while pending:
                error, leaving = pending.pop()
                marker = id(error)
                if leaving:
                    active.remove(marker)
                    continue
                if marker in active:
                    return None
                if marker in visited:
                    continue
                visited.add(marker)
                if len(visited) > 128:
                    return None
                active.add(marker)
                pending.append((error, True))
                children = [error.__cause__, error.__context__]
                if group_type and isinstance(error, group_type):
                    if len(error.exceptions) > 128 - len(visited):
                        return None
                    children.extend(error.exceptions)
                elif not group_type and hasattr(error, "exceptions"):
                    # Python 3.10 may use an exception-group backport whose
                    # member contract is not known here.
                    return None
                if len(pending) + len(children) > 256:
                    return None
                pending.extend(
                    (item, False) for item in children if isinstance(item, BaseException)
                )
        except Exception:  # noqa: BLE001 - an unreadable chain cannot be safely modified
            return None
        return visited

    existing = graph(later)
    prior = graph(earlier)
    if existing is not None and id(earlier) in existing:
        # The linked node may only be in a suppressed context or group member.
        logger.warning("earlier process-group signal failed (%s)", type(earlier).__name__)
        return
    if (
        existing is None
        or prior is None
        or id(later) in prior
        or later.__cause__ is not None
        or later.__context__ is not None
    ):
        logger.warning(
            "earlier process-group signal failed (%s); could not safely attach its exception",
            type(earlier).__name__,
        )
        return
    later.__cause__ = earlier


async def aterminate_process_group(
    proc: Any,
    *,
    grace: float | None = None,
    sig_first: signal.Signals = signal.SIGTERM,
    group_witnesses: tuple[tuple[int, float], ...] | None = None,
    expected_marker: str | None = None,
    signal_gate: SignalGate | None = None,
) -> None:
    """End a child and, with spawn-bound witnesses, its process group.

    Omitting ``group_witnesses`` is fail-closed for group signalling and still
    cleans up the direct child. With witnesses, wait up to ``grace`` after the
    first signal and then escalate to SIGKILL; ``grace=None`` skips that wait.

    ``expected_marker`` is accepted for call-site compatibility and is not
    read. The marker is verified where the witnesses are captured, so by the
    time it reaches here the witness set either proves the group is ours or
    nothing does; re-checking a name at signal time would add no authority.

    When supplied, ``signal_gate`` serializes every group and direct-child
    signal with release. It does not authorize a group without witnesses, and
    it cannot bound blocking synchronous identity checks or signal calls.
    """
    pgid = _safe_pgid(proc)
    witnesses = group_witnesses or ()
    if grace is None:
        # No prior SIGTERM/wait: signal group AND direct child directly. The
        # child's own signal does not depend on the group signal succeeding.
        try:
            if pgid is not None:
                _guard_signal(
                    signal_gate,
                    lambda: signal_group_if_witnessed(pgid, witnesses, signal.SIGKILL),
                    skipped=False,
                )
        finally:
            with contextlib.suppress(ProcessLookupError, OSError):
                _guard_signal(
                    signal_gate, lambda: _signal_child(proc, "kill", witnesses), skipped=None
                )
        return
    # A failed initial group signal does not remove the spawn-bound witnesses.
    # Keep the child cleanup independent and retry an unexpected failure only
    # after grace, with the same witnesses checked again at the signal boundary.
    group_error: Exception | None = None
    try:
        outcome = _guard_signal(
            signal_gate,
            lambda: _signal_group_outcome(pgid, witnesses, sig_first),
            skipped="unverifiable",
        )
    except Exception as exc:
        group_error = exc
        outcome = "error"
    finally:
        # A terminate that fails leaves the forced kill below to end the child.
        try:
            with contextlib.suppress(ProcessLookupError, OSError):
                _guard_signal(
                    signal_gate, lambda: _signal_child(proc, "terminate", witnesses), skipped=None
                )
        except BaseException as exc:
            if group_error is not None:
                _attach_prior_group_error(exc, group_error)
            raise
    if outcome == "denied":
        logger.warning("permission denied signalling process group %s", pgid)
    group = pgid if outcome in {"sent", "error"} and witnesses else None
    # Bound the grace wait with an anyio cancel scope, not asyncio.wait_for:
    # wait_for raises "no running event loop" on an AnyIO/Trio task before the
    # timeout policy can apply, so the forced-kill escalation never fires.
    try:
        with move_on_after(grace) as scope:
            await _await_child_exit(proc)
            # The child's exit does not prove its group is empty.
            while group is not None and _group_has_members(group):
                await sleep(_POLL_MAX_SECONDS)
        if scope.cancelled_caught:
            try:
                if group is not None:
                    # The original witnesses are rechecked before escalation.
                    # The remaining check-to-signal race is documented in
                    # docs/internals/ln-primitives.md#signalling-a-group.
                    retry = _guard_signal(
                        signal_gate,
                        lambda: _signal_group_outcome(group, witnesses, signal.SIGKILL),
                        skipped="unverifiable",
                    )
                    if retry == "denied":
                        logger.warning("permission denied signalling process group %s", group)
            except Exception as exc:
                if group_error is not None:
                    _attach_prior_group_error(exc, group_error)
                group_error = exc
            finally:
                with contextlib.suppress(ProcessLookupError, OSError):
                    _guard_signal(
                        signal_gate, lambda: _signal_child(proc, "kill", witnesses), skipped=None
                    )
            with move_on_after(grace), contextlib.suppress(Exception):
                await _await_child_exit(proc)
    except BaseException as exc:
        if group_error is not None:
            _attach_prior_group_error(exc, group_error)
        raise
    if group_error is not None:
        raise group_error


async def _wait_proc(proc: Any, grace: float = 2.0) -> None:
    """Wait at most *grace* seconds for a killed child to exit; never raises an error."""
    with contextlib.suppress(Exception):
        await asyncio.wait_for(proc.wait(), timeout=grace)


def _spawn_witnesses(
    proc: Any, leader_created: float | None, group_marker: str
) -> tuple[tuple[int, float], ...]:
    """Members that prove a spawned child's group is still the one it started.

    The spawn marker lets a surviving member stand in for a leader that has already
    exited, which is the usual case when the child returned while a process it started
    still holds its pipes.
    """
    if leader_created is None:
        return ()
    return capture_group_witnesses(
        proc,
        expected_leader_created=leader_created,
        expected_marker=group_marker,
    )


async def _end_spawned_group(proc: Any, leader_created: float | None, group_marker: str) -> None:
    """Kill a spawned child and the process group it leads, then wait for the child.

    The kill is sent before the first suspension point, so it reaches the group even
    when the caller's task is being cancelled. The wait is shielded from a cancelled
    scope; a second native cancellation can cut it short, and the event loop's child
    watcher still reaps the killed child.
    """
    group_witnesses = _spawn_witnesses(proc, leader_created, group_marker)
    await aterminate_process_group(proc, grace=None, group_witnesses=group_witnesses)
    _close_group_launch(proc)
    await shield(_wait_proc, proc)


def _close_group_launch(proc: Any) -> None:
    """Close the lifeline of the sentinel in *proc*'s group, which then leaves the group.

    Called once the group has been read and signalled, or once the command has returned:
    the sentinel is the member that proves the group is this spawn's after the command exits.
    """
    launch = getattr(proc, "_lionagi_group_launch", None)
    if isinstance(launch, GroupLaunch):
        launch.close()


async def _spawn_in_group(
    argv: Sequence[str],
    env: dict[str, str],
    group_marker: str,
    *,
    stdin: int = asyncio.subprocess.PIPE,
    stderr: int = asyncio.subprocess.PIPE,
) -> tuple[asyncio.subprocess.Process, float | None]:
    # Started through the group launcher (GroupLaunch), so the group keeps a member teardown
    # can read after the command has exited. The pid, start time and exit status are the
    # command's own.
    launch = GroupLaunch(argv)
    proc = await launch.spawn(
        stdin=stdin,
        stdout=asyncio.subprocess.PIPE,
        stderr=stderr,
        start_new_session=True,
        env=env,
    )
    # Bound before the exec report is read, while the launcher still holds the pid and its
    # environment carries the marker. A command that exits at once can be collected by the event
    # loop while the report is read, and a leader looked for after that is gone.
    leader_created = observe_process_group_leader(
        getattr(proc, "pid", None),
        expected_marker=group_marker,
    )
    try:
        exec_error = await launch.exec_error()
    except BaseException:
        # The command has been released and may be running, and the caller never gets the handle.
        await _end_spawned_group(proc, leader_created, group_marker)
        raise
    if exec_error is not None:
        # The launcher ended the group it made, the sentinel with it; collect the launcher.
        launch.close()
        await _wait_proc(proc)
        raise exec_error
    return proc, leader_created


def _end_abandoned_spawn(group_marker: str, spawn: asyncio.Future) -> None:
    """Kill the group of a child whose caller was cancelled while it was being spawned.

    Runs as the spawn task's done-callback, after the caller has already unwound, so
    the kill is synchronous and the loop's child watcher reaps the child.
    """
    if spawn.cancelled() or spawn.exception() is not None:
        return
    proc, leader_created = spawn.result()
    terminate_process_group(
        proc,
        grace=None,
        group_witnesses=_spawn_witnesses(proc, leader_created, group_marker),
    )
    _close_group_launch(proc)


async def communicate_in_process_group(
    argv: Sequence[str], stdin: bytes, *, timeout: float
) -> tuple[int | None, bytes, bytes]:
    """Run *argv* in a session of its own, feed it *stdin*, and return its exit and output.

    The child inherits this process's environment without the state-store URL
    or automatic migration opt-in.

    Whatever ends the exchange early -- the timeout, a failed exchange, a cancelled
    caller, including one cancelled while the child is being started -- kills the
    child's whole process group before the exception leaves, so neither the command nor
    anything it started keeps running once it is given up on. The timeout raises the
    event loop's timeout error, ``asyncio.TimeoutError`` before Python 3.11.

    The child is started through the group launcher (:class:`GroupLaunch`), so the group
    can still be proven this call's after the command has exited and left only a platform
    binary such as ``/bin/sleep`` behind, whose environment macOS does not disclose. That
    costs one more interpreter start per call, about 10 ms. A command that cannot be
    executed raises the :class:`OSError` the spawn would have raised.
    """
    child_env, group_marker = prepare_process_group_env(env_without_state_store_settings())
    proc = None
    leader_created = None
    try:
        # Shielded: the OS has started the child before the spawn call returns, so a
        # cancellation landing inside it would otherwise lose the only handle to that
        # child's group. The done-callback kills the group once the handle arrives.
        spawn = asyncio.ensure_future(_spawn_in_group(argv, child_env, group_marker))
        try:
            proc, leader_created = await shield_quietly(spawn)
        except BaseException:
            spawn.add_done_callback(partial(_end_abandoned_spawn, group_marker))
            raise
        stdout_bytes, stderr_bytes = await asyncio.wait_for(
            proc.communicate(stdin), timeout=timeout
        )
    except BaseException:
        if proc is not None:
            await _end_spawned_group(proc, leader_created, group_marker)
            # A scope cancelled during the shielded wait is delivered here, so it is
            # not replaced by the error the caller turns this exception into.
            await checkpoint_if_cancelled()
        raise
    _close_group_launch(proc)
    return proc.returncode, stdout_bytes, stderr_bytes
