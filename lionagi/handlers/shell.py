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
call. A call cancelled while the shell is still being started never runs its line. A process that
leaves the group on purpose (a new session) is not ended; its output is read for a few seconds more
and then cut, and the result says so.

What the line prints is kept up to `_KEEP` bytes a stream, its first half and its last, so a line
that prints without end costs a bounded amount of memory; the result says how much was cut.
"""

from __future__ import annotations

import asyncio
import os
import time
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from lionagi.runtime import _child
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


async def _keep(stream: asyncio.StreamReader, kept: _Kept) -> None:
    while data := await stream.read(64 * 1024):
        kept.add(data)


async def _run(command: str, cwd: Path, timeout: float) -> dict[str, Any]:
    started = time.monotonic()
    shell = await _child.start("bash", "-o", "pipefail", "-c", command, cwd=cwd, env=_env())
    out, err = _Kept(), _Kept()
    reading = [
        asyncio.ensure_future(_keep(shell.stdout, out)),
        asyncio.ensure_future(_keep(shell.stderr, err)),
    ]
    timed_out = False
    try:
        # the line's own exit, not the end of its output, which a background process may hold; what
        # the line left running in its group is killed as it exits
        try:
            async with asyncio.timeout(timeout):
                await shell.wait()
        except TimeoutError:
            timed_out = True
            shell.stop(kill=True)
            await shell.wait()
        _, cut = await asyncio.wait(reading, timeout=_DRAIN_S)
    finally:
        shell.stop(kill=True)  # a cancelled call leaves nothing of the line running
        shell.close()  # the pipes, still open where a process outside the group holds them
        for task in reading:
            task.cancel()
    stderr = err.text()
    if timed_out:
        stderr = (stderr + f"\nended at the {timeout:g}s timeout").strip()
    if cut:
        stderr = (stderr + "\n" + _CUT).strip()
    rc = shell.returncode
    return {
        "rc": 128 - rc if rc < 0 else rc,  # a process ended by signal N reads as a shell's 128 + N
        "stdout": out.text(),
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
