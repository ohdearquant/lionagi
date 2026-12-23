"""A program run as the leader of its own process group, under asyncio, whose group is ended while its
number is still the program's.

A group's number is reserved only while a process is in the group or its leader is uncollected. A
signal sent once the leader is collected and the group is empty may reach another group the system
gave the number to. asyncio collects a child before it says the child has exited, so this module
starts the program itself: a thread sees the exit without collecting the program, kills whatever the
program left in its group, and only then collects it. After that the group is never signalled. Where
a platform offers no way to see an exit without collecting, the one signal follows the collection at
once.

No other module of the runtime uses this one. It is here because the backends and the handlers both
start programs, and the runtime is what both may import.

Where there are no process groups (Windows) asyncio starts the program, and the program alone is
stopped.
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import os
import select
import signal
import subprocess
import threading
import time
from collections.abc import Mapping
from typing import Any

__all__ = ("Child", "start")

_GROUPS = hasattr(os, "killpg")
_LIMIT = 64 * 1024  # what a stream holds unread before it stops reading, asyncio's own default
_DRAIN_S = 5.0  # how long output may still arrive once the group is ended
_POLL_S = 0.02  # between looks at a program whose exit cannot be watched
_UNKNOWN = 255  # the exit code, as in asyncio, of a program that other code collected


class Child:
    """A started program: its pid, its streams, and its exit code once it has been collected. What it
    leaves in its process group is killed as it exits."""

    def __init__(
        self,
        proc: subprocess.Popen[bytes] | asyncio.subprocess.Process,
        stdin: asyncio.StreamWriter | None,
        stdout: asyncio.StreamReader,
        stderr: asyncio.StreamReader,
        pipes: tuple[Any, ...] = (),
    ) -> None:
        self._proc = proc
        self.pid = proc.pid
        self.stdin, self.stdout, self.stderr = stdin, stdout, stderr
        self._pipes = pipes
        self._group = threading.Lock()  # held to signal the group, and from its last signal to
        self._code: int | None = None  # the program's collection, which sets this
        self._exited = asyncio.Event()

    @property
    def returncode(self) -> int | None:
        if isinstance(self._proc, asyncio.subprocess.Process):
            return self._proc.returncode
        return self._code

    async def wait(self) -> int:
        """Wait for the exit, whoever still holds the program's pipes; its exit code."""
        if isinstance(self._proc, asyncio.subprocess.Process):
            return await self._proc.wait()
        await self._exited.wait()
        assert self._code is not None
        return self._code

    def stop(self, *, kill: bool) -> None:
        """Terminate, or kill, the program's process group. A program already collected is not
        signalled, nor is its group: the number may be another's by then."""
        if isinstance(self._proc, asyncio.subprocess.Process):
            with contextlib.suppress(ProcessLookupError):
                self._proc.kill() if kill else self._proc.terminate()
            return
        with self._group:
            if self._code is None:
                self._signal(signal.SIGKILL if kill else signal.SIGTERM)

    def close(self) -> None:
        """Close this side of the pipes, which a process outside the group may still hold."""
        for pipe in self._pipes:
            if not isinstance(pipe, asyncio.WriteTransport):
                pipe.close()
            elif not pipe.is_closing() or pipe.get_write_buffer_size():
                pipe.abort()  # what it still holds is dropped; one that has closed refuses this

    async def end(self) -> None:
        """Kill the group, wait for the program, and let its pipes run out for up to `_DRAIN_S`: a
        process that left the group can hold them open."""
        self.stop(kill=True)
        try:
            await self.wait()
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(_DRAIN_S):
                    for stream in (self.stdout, self.stderr):
                        while await stream.read(_LIMIT):
                            pass
        finally:
            self.close()

    async def communicate(self, data: bytes | None, timeout: float) -> tuple[bytes, bytes]:
        """What the program printed, given `data` on its stdin. On a timeout or a cancel it is ended,
        with its group, before the exception goes on."""
        try:
            async with asyncio.timeout(timeout):
                out, err, _ = await asyncio.gather(
                    self.stdout.read(), self.stderr.read(), self._feed(data)
                )
                await self.wait()
                return out, err
        except BaseException:
            await self.end()
            raise

    async def _feed(self, data: bytes | None) -> None:
        if self.stdin is None:
            return
        with contextlib.suppress(ConnectionError):  # it exited, or closed its input, unread
            if data:
                self.stdin.write(data)
                await self.stdin.drain()
        self.stdin.close()

    def _signal(self, number: int) -> None:
        # macOS refuses (EPERM) to signal a group that holds only an exited, uncollected program
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(self.pid, number)

    def _watch(self, loop: asyncio.AbstractEventLoop) -> None:
        """In a thread of its own: see the exit, kill what is left of the group, collect the
        program, and tell the loop."""
        try:
            seen = _see_exit(self.pid)
        except ChildProcessError:  # collected by other code of this process: the number is gone
            with self._group:
                self._code = _UNKNOWN
        else:
            while self._code is None:
                with self._group:
                    if seen:
                        self._signal(signal.SIGKILL)
                        self._code = _collect(self.pid, 0)
                    elif (code := _collect(self.pid, os.WNOHANG)) is not None:
                        self._signal(signal.SIGKILL)  # it could only be seen by collecting it
                        self._code = code
                if self._code is None:
                    time.sleep(_POLL_S)
        self._proc.returncode = self._code  # so that Popen does not look for the program again
        with contextlib.suppress(RuntimeError):  # the loop has closed: nothing waits
            loop.call_soon_threadsafe(self._exited.set)


def _collect(pid: int, options: int) -> int | None:
    """Collect the child `pid`: its exit code, or None while it runs under WNOHANG. Not by
    `Popen.wait`, which answers 0, a success, for a program that other code collected."""
    try:
        found, status = os.waitpid(pid, options)
    except ChildProcessError:
        return _UNKNOWN
    return os.waitstatus_to_exitcode(status) if found else None


def _see_exit(pid: int) -> bool:
    """Block until the child `pid` has exited, leaving it uncollected. False at once when this
    platform, or this moment, offers no way to see that. ChildProcessError when it is no longer this
    process's child."""
    if hasattr(select, "kqueue"):  # macOS and the BSDs
        with contextlib.suppress(OSError):  # no descriptor left for it
            queue = select.kqueue()
            try:
                exits = select.kevent(
                    pid,
                    filter=select.KQ_FILTER_PROC,
                    flags=select.KQ_EV_ADD | select.KQ_EV_ONESHOT,
                    fflags=select.KQ_NOTE_EXIT,
                )
                (event,) = queue.control([exits], 1, None)
            finally:
                queue.close()
            # a refused watch comes back as an event too; ESRCH says it has exited already
            if not event.flags & select.KQ_EV_ERROR or event.data == errno.ESRCH:
                return True
    if hasattr(os, "waitid"):
        os.waitid(os.P_PID, pid, os.WEXITED | os.WNOWAIT)
        return True
    return False


async def start(
    *argv: str,
    stdin: bool = False,
    cwd: str | os.PathLike[str] | None = None,
    env: Mapping[str, str] | None = None,
    limit: int = _LIMIT,
) -> Child:
    """Start `argv` with its output on pipes, and its input too when `stdin`, else nothing on it.

    The pipes are connected first and nothing is awaited once the program is started, so a start
    that is cancelled has started nothing. Raises OSError when the program cannot be started."""
    if not _GROUPS:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.PIPE if stdin else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=cwd,
            env=env,
            limit=limit,
        )
        assert proc.stdout is not None and proc.stderr is not None
        return Child(proc, proc.stdin, proc.stdout, proc.stderr)
    loop = asyncio.get_running_loop()
    theirs: list[int] = []  # the program's ends of the pipes, closed here once it has them
    files: list[Any] = []
    pipes: list[Any] = []

    async def connect(*, writes: bool) -> tuple[asyncio.StreamReader, Any, Any]:
        reading, writing = os.pipe()
        theirs.append(reading if writes else writing)
        files.append(
            os.fdopen(writing, "wb", buffering=0) if writes else os.fdopen(reading, "rb", 0)
        )
        stream = asyncio.StreamReader(limit=limit, loop=loop)
        joined = loop.connect_write_pipe if writes else loop.connect_read_pipe
        pipe, protocol = await joined(
            lambda: asyncio.StreamReaderProtocol(stream, loop=loop), files[-1]
        )
        pipes.append(pipe)
        return stream, pipe, protocol

    try:
        writer = None
        if stdin:
            stream, pipe, protocol = await connect(writes=True)
            writer = asyncio.StreamWriter(pipe, protocol, stream, loop)
        out, err = (await connect(writes=False))[0], (await connect(writes=False))[0]
        started = subprocess.Popen(  # noqa: S603 -- the caller's program, no shell
            argv,
            stdin=theirs[0] if stdin else subprocess.DEVNULL,
            stdout=theirs[-2],
            stderr=theirs[-1],
            cwd=cwd,
            env=env,
            start_new_session=True,  # its own process group, whose number is its pid
        )
        child = Child(started, writer, out, err, tuple(pipes))
        try:
            threading.Thread(
                target=child._watch, args=(loop,), name=f"child-{child.pid}", daemon=True
            ).start()
        except RuntimeError as e:  # no thread to be had, so nothing would see it exit
            child.stop(kill=True)
            started.wait()
            raise OSError(errno.EAGAIN, f"no thread to watch it: {e}") from e
    except BaseException:
        for pipe in pipes:
            pipe.close()
        for file in files:  # one whose connecting was cut short has no transport to close it
            file.close()
        raise
    finally:
        for fd in theirs:
            os.close(fd)
    return child
