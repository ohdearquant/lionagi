# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Start a command in a process group that keeps a member after the command has exited.

Run as ``python -I <this file> LIFELINE STATUS GO [--executable PATH] -- COMMAND...``, already
the leader of a new session and group. It imports the standard library only and is run by path in isolated mode, so
nothing from the working directory, the environment or the user's site is imported here.

It forks a sentinel into the group: a second interpreter that inherits the environment, and so
the group's spawn marker, holds ``/dev/null`` on its standard streams and waits on LIFELINE
until the process holding the write end closes it or ends. The sentinel is forked twice, so it
is never a child of the command. The launcher then closes its own LIFELINE and waits for one
byte on GO, which the spawner sends once it has bound this pid, the group's leader, to its
spawn: a command that exits at once could otherwise be collected before the spawner reads its
start time. GO closed with no byte, because the spawner gave up or ended, is a failed exec. It
then execs COMMAND in its own pid, which therefore stays the group's leader. With ``--executable`` it execs PATH
with COMMAND as its argv, as ``subprocess`` does with ``executable=``. A successful exec closes STATUS; a
failed one writes the errno there, ends the group it made (the sentinel with it) and exits.

See ``lionagi.ln._proc.GroupLaunch``.
"""

import errno
import os
import signal
import sys

# What the sentinel runs. It returns when every write end of the lifeline is closed.
_SENTINEL = "import os, sys\nfd = int(sys.argv[1])\nwhile os.read(fd, 4096):\n    pass\n"


def _start_sentinel(lifeline: int) -> None:
    """Fork the sentinel twice, so the command never has it as a child. Never raises."""
    try:
        middle = os.fork()
    except OSError:
        return  # the group goes without a sentinel, as it did before there was one
    if middle == 0:
        try:
            if os.fork() == 0:
                try:
                    null = os.open(os.devnull, os.O_RDWR)
                    for fd in (0, 1, 2):
                        os.dup2(null, fd)
                    # Every other descriptor here is close-on-exec: the launcher was started
                    # with close_fds, and STATUS was made non-inheritable before this fork.
                    argv = [sys.executable, "-I", "-c", _SENTINEL, str(lifeline)]
                    os.execv(sys.executable, argv)  # noqa: S606 (no shell: argv is ours)
                finally:
                    os._exit(127)
        finally:
            os._exit(0)
    try:
        os.waitpid(middle, 0)
    except ChildProcessError:
        pass


def main(argv: list[str]) -> None:
    status = -1
    try:
        lifeline, status, go = int(argv[1]), int(argv[2]), int(argv[3])
        rest = argv[4:]
        executable = None
        if len(rest) >= 2 and rest[0] == "--executable":
            executable, rest = rest[1], rest[2:]
        if len(rest) < 2 or rest[0] != "--":
            raise OSError(22, "usage: LIFELINE STATUS GO [--executable PATH] -- COMMAND...")
        command = rest[1:]
        os.set_inheritable(status, False)
        os.set_inheritable(go, False)
        _start_sentinel(lifeline)
        os.close(lifeline)
        # Held until the spawner has bound this pid to its spawn; until then the pid is this
        # interpreter's, whose environment carries the spawn marker.
        released = os.read(go, 1)
        os.close(go)
        if released != b"1":
            raise OSError(errno.ECANCELED, "the spawner did not release the command")
        # The interpreter ignores these at start and an ignored signal stays ignored across
        # exec; a command subprocess starts directly gets them back at their defaults.
        for name in ("SIGPIPE", "SIGXFZ", "SIGXFSZ"):
            number = getattr(signal, name, None)
            if number is not None:
                signal.signal(number, signal.SIG_DFL)
        # The command the caller would have handed subprocess, exec'd as subprocess would.
        os.execvp(command[0] if executable is None else executable, command)  # noqa: S606
    except BaseException as exc:
        number = exc.errno if isinstance(exc, OSError) and exc.errno else 22
        try:
            if status >= 0:
                os.write(status, str(number).encode())
        finally:
            # The sentinel is already in the group and nothing else runs in it yet, so the
            # group is ended with it, but only a group this process leads.
            try:
                if os.getpgrp() == os.getpid():
                    os.killpg(os.getpid(), signal.SIGKILL)
            finally:
                os._exit(127)


if __name__ == "__main__":
    main(sys.argv)
