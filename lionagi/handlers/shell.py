"""`bash` as a runtime handler (lionagi ADR-0157 D9 and Amendment 3): one line under
`bash -o pipefail` from a directory, ended with its process group.

The shell is not confined to that directory. The path rules of `LocalTree` bind the file tools and
not a shell: a command reads and writes whatever this process's user may, and reaches the network
when the host does. Confinement is the host's job (a container, a virtual machine, a user of its
own), so an application turns `bash` on by name only on a host that provides it.

The shell is handed a short list of this process's environment and no credential, but that does
not hide one from it: a process of the same user can read this process's environment
(`/proc/<pid>/environ` on Linux, the process arguments on macOS). A credential the shell must not
reach is kept out of this process too, by the host that confines it.

The line runs in a process group of its own. When it ends, when its deadline passes, or when the
call is cancelled, the whole group is killed, so nothing it started in the background outlives the
call. A call cancelled while the shell is still being started never runs its line. A process that leaves the group on purpose (a new session) is not ended; its output is read
for a few seconds more and then cut, and the result says so.

What the line prints is kept up to `_KEEP` bytes a stream, its first half and its last, so a line
that prints without end costs a bounded amount of memory; the result says how much was cut.
"""

from __future__ import annotations

import asyncio
import os
import signal
import time
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from lionagi.runtime.actor import Context, Handler

__all__ = ("Bash", "bash_handler")

# the names the shell's own environment is given from this process's: home, user, path, shell,
# temporary directory, locale and time zone. It is the child's environment that carries no
# credential; this process's is not out of its reach (see the module description). The backends
# keep the same names (ADR-0157 D6).
_ENV_KEPT = (
    "HOME",
    "USER",
    "LOGNAME",
    "PATH",
    "SHELL",
    "TMPDIR",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TZ",
)
_DRAIN_S = 5.0  # how long output may still arrive once the group is ended
_ABANDON_S = 1.0  # how long a cancelled start may take to see its shell exit
_CUT = "output after the line ended was cut: a process outside its group still held it"
_KEEP = 1024 * 1024  # bytes of a stream kept: its first half and its last half


class Bash(BaseModel):
    """Run one shell line with `bash -o pipefail -c` from the tree's root. It is not confined to
    the tree: it runs as this process's user, with what that user can read, write and reach. The
    line's process group is ended when it ends. Returns rc, stdout, stderr, elapsed and
    timed_out; a stream over a megabyte keeps its start and its end and says how much was cut."""

    command: str = Field(
        min_length=1,
        description="one shell line; a pipeline's rc is that of its last command to fail, so "
        "`pytest | tail` still fails when pytest does",
    )
    timeout: float = Field(
        default=120,
        gt=0,
        le=3600,
        description="seconds; the line and its process group are ended at this",
    )


def _env() -> dict[str, str]:
    return {name: os.environ[name] for name in _ENV_KEPT if name in os.environ}


class _Kept:
    """One stream's output, at most `_KEEP` bytes of it: the first half as it came, then the
    latest half, with a count of the bytes dropped between them."""

    def __init__(self) -> None:
        self.head, self.tail = bytearray(), bytearray()
        self.dropped = 0

    def add(self, data: bytes) -> None:
        room = _KEEP // 2 - len(self.head)
        if room > 0:
            self.head += data[:room]
            data = data[room:]
        self.tail += data
        over = len(self.tail) - (_KEEP - _KEEP // 2)
        if over > 0:
            del self.tail[:over]
            self.dropped += over

    def text(self) -> str:
        if not self.dropped:
            return (self.head + self.tail).decode("utf-8", "replace")
        cut = f"\n[{self.dropped} bytes of output cut here]\n"
        return self.head.decode("utf-8", "replace") + cut + self.tail.decode("utf-8", "replace")


def _end_group(pgid: int) -> None:
    try:
        os.killpg(pgid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):  # the group is already gone
        pass


class _Line(asyncio.SubprocessProtocol):
    """What the line printed, with its exit and the end of its output kept apart: a process left
    holding the output does not hold up the exit."""

    def __init__(self) -> None:
        loop = asyncio.get_running_loop()
        self.out, self.err = _Kept(), _Kept()
        self.exited: asyncio.Future[None] = loop.create_future()
        self.drained: asyncio.Future[None] = loop.create_future()
        self._open = {1, 2}

    def pipe_data_received(self, fd: int, data: bytes) -> None:
        (self.out if fd == 1 else self.err).add(data)

    def pipe_connection_lost(self, fd: int, exc: Exception | None) -> None:
        self._open.discard(fd)
        if not self._open and not self.drained.done():
            self.drained.set_result(None)

    def process_exited(self) -> None:
        if not self.exited.done():
            self.exited.set_result(None)


def _close_unclaimed(create: asyncio.Future) -> None:
    """Close the pipes of a shell whose start finished after its caller had gone."""
    if not create.cancelled() and create.exception() is None:
        create.result()[0].close()


async def _start(command: str, cwd: Path) -> tuple[asyncio.SubprocessTransport, _Line]:
    """Start the shell, which holds the line until its pid is in hand here. A call cancelled before
    that has no group to end, so the shell is never told to go on and leaves without running the
    line."""
    held, go = os.pipe()
    try:
        # it reads one line from the pipe, closes it, and becomes the shell that runs the command;
        # with the other end closed instead, the read fails and it ends there
        hold = f'read -r _ <&{held} && exec {held}<&- && exec bash -o pipefail -c "$0"'
        create = asyncio.ensure_future(
            asyncio.get_running_loop().subprocess_exec(
                _Line,
                "bash",
                "-c",
                hold,
                command,
                cwd=cwd,
                env=_env(),
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                pass_fds=(held,),
                start_new_session=True,  # its own process group, whose id is its pid
            )
        )
        try:
            await asyncio.wait({create})  # a cancelled wait leaves the start as it is
            started = create.result()
        except BaseException:
            create.add_done_callback(_close_unclaimed)
            create.cancel()
            # A cancelled start kills the shell and waits for its exit. In Python 3.11 and 3.12 a
            # closing event loop can leave that wait with nothing to end it, and the loop then
            # never closes; the second cancel ends it.
            try:
                await asyncio.wait({create}, timeout=_ABANDON_S)
            finally:
                create.cancel()
            raise
        os.write(go, b"\n")  # this process still holds the reading end, so the write cannot fail
        return started
    finally:
        os.close(go)
        os.close(held)


async def _run(command: str, cwd: Path, timeout: float) -> dict[str, Any]:
    started = time.monotonic()
    transport, line = await _start(command, cwd)
    pgid = transport.get_pid()
    try:
        # the line's own exit, not the end of its output, which a background process may hold;
        # `asyncio.wait` leaves the future as it is when the time runs out or the call is cancelled
        exited, _ = await asyncio.wait({line.exited}, timeout=timeout)
        timed_out = not exited
        _end_group(pgid)  # what the line left running in the background ends with it
        await line.exited
        drained, _ = await asyncio.wait({line.drained}, timeout=_DRAIN_S)
        cut = not drained
    except BaseException:  # a cancelled call leaves nothing of the line running
        _end_group(pgid)
        raise
    finally:
        transport.close()  # the pipes, still open where a process outside the group holds them
    stderr = line.err.text()
    if timed_out:
        stderr = (stderr + f"\nended at the {timeout:g}s timeout").strip()
    if cut:
        stderr = (stderr + "\n" + _CUT).strip()
    rc = transport.get_returncode()
    rc = -1 if rc is None else rc
    return {
        "rc": 128 - rc if rc < 0 else rc,  # a process ended by signal N reads as a shell's 128 + N
        "stdout": line.out.text(),
        "stderr": stderr,
        "elapsed": round(time.monotonic() - started, 2),
        "timed_out": timed_out,
    }


def bash_handler(root: str | os.PathLike[str]) -> Handler:
    """A `bash` handler that runs each line from the directory `root`. It writes (effect "write").
    The line is not confined to `root`; see this module's description."""
    cwd = Path(root).resolve()
    if not cwd.is_dir():
        raise NotADirectoryError(f"{root} is not a directory")

    async def bash(req: Bash, ctx: Context) -> dict[str, Any]:
        return await _run(req.command, cwd, req.timeout)

    return Handler(Bash, bash, effect="write")
