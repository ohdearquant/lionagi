"""`lionagi.runtime._child`: a program's process group is ended while its number is still the
program's, whichever of its callers started it, and a start cancelled has started nothing."""

import asyncio
import errno
import gc
import os
import select
import signal
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from lionagi.runtime import _child

pytestmark = pytest.mark.skipif(not hasattr(os, "killpg"), reason="process groups are POSIX")

# it exits at once and leaves a process in its group that holds its output
_LEAVES = "sleep 30 & echo $!; exit 3"
# the process left behind is in a session of its own, so ending the group does not end it
_ESCAPES = (
    "import os, subprocess, sys; "
    "p = subprocess.Popen(['sleep', '30'], start_new_session=True); print(p.pid, flush=True); "
    "os._exit(0) if len(sys.argv) < 2 else __import__('time').sleep(30)"
)


def _go(main, within: float = 30.0):
    return asyncio.run(asyncio.wait_for(main, within))


def _gone(pid: int, within: float = 5.0) -> bool:
    until = time.monotonic() + within
    while time.monotonic() < until:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.02)
    return False


def _open() -> int:
    gc.collect()  # else what an earlier test left may be closed between two counts
    return len(os.listdir("/dev/fd"))


class _Queue:
    """What `_child` uses of a kqueue, by way of waitid, where the system has no kqueue. As there, a
    watch asked for a program that has exited is refused with ESRCH."""

    def control(self, changes, most, timeout=None):
        if changes:
            self.pid = changes[0].ident
            if os.waitid(os.P_PID, self.pid, os.WEXITED | os.WNOWAIT | os.WNOHANG) is not None:
                raise ProcessLookupError(errno.ESRCH, "exited")
        else:
            os.waitid(os.P_PID, self.pid, os.WEXITED | os.WNOWAIT)
        return []

    def close(self):
        pass


def _select(monkeypatch, **has):
    """`has` is all `_child` finds in `select`; the event loop keeps the real one."""
    monkeypatch.setattr(_child, "select", SimpleNamespace(**has))


def _with_kqueue(monkeypatch, queue):
    names = ("KQ_FILTER_PROC", "KQ_EV_ADD", "KQ_EV_ONESHOT", "KQ_NOTE_EXIT")
    _select(
        monkeypatch,
        kqueue=queue,
        kevent=lambda ident, **asked: SimpleNamespace(ident=ident),
        **dict.fromkeys(names, 0),
    )


@pytest.fixture(params=["waitid", "kqueue"])
def watched(request, monkeypatch):
    """Each way there is to see an exit."""
    if request.param == "kqueue":
        if not hasattr(select, "kqueue"):
            _with_kqueue(monkeypatch, _Queue)
    elif not hasattr(os, "waitid"):
        pytest.skip("this Python has no os.waitid here")
    else:
        _select(monkeypatch)


@pytest.fixture
def signals(monkeypatch):
    """Each signal sent to a group: its number, the signal, and whether the program that leads the
    group was still uncollected, so the number was still its own."""
    sent = []
    killpg = os.killpg

    def recorded(group, number):
        try:
            os.kill(group, 0)  # an exited program not yet collected still answers this
            held = True
        except ProcessLookupError:
            held = False
        sent.append((group, number, held))
        killpg(group, number)

    monkeypatch.setattr(os, "killpg", recorded)
    return sent


@pytest.mark.usefixtures("watched")
@pytest.mark.parametrize("line", ["exit 3", _LEAVES], ids=["left nothing", "left a process"])
def test_the_group_is_signalled_before_the_program_is_collected_and_never_after(signals, line):
    async def main():
        child = await _child.start("sh", "-c", line)
        code = await child.wait()
        child.stop(kill=True)
        child.stop(kill=False)
        await child.end()
        return child, code

    child, code = _go(main())
    assert code == child.returncode == 3
    assert signals == [(child.pid, signal.SIGKILL, True)]


@pytest.mark.usefixtures("watched")
def test_a_process_left_behind_ends_and_does_not_hold_up_the_exit():
    async def main():
        return await (await _child.start("sh", "-c", _LEAVES)).communicate(None, 20)

    out, err = _go(main())
    assert err == b"" and _gone(int(out))


@pytest.mark.usefixtures("watched")
def test_a_program_has_no_exit_code_until_it_exits_and_a_terminated_one_says_so():
    async def main():
        child = await _child.start("cat", stdin=True)
        await asyncio.sleep(0.1)
        before = child.returncode
        child.stop(kill=False)
        code = await child.wait()
        await child.end()
        return before, code

    assert _go(main()) == (None, -signal.SIGTERM)


@pytest.mark.usefixtures("watched")
def test_a_program_that_exits_before_it_is_watched_is_seen(monkeypatch, signals):
    popen = subprocess.Popen

    def exited(*args, **kwargs):
        program = popen(*args, **kwargs)
        time.sleep(0.3)
        return program

    monkeypatch.setattr(subprocess, "Popen", exited)

    async def main():
        return await (await _child.start("sh", "-c", "exit 3")).wait()

    assert _go(main(), 10) == 3
    assert [held for _, _, held in signals] == [True]


@pytest.mark.parametrize("before", [True, False], ids=["before its exit is seen", "after"])
def test_a_program_collected_by_other_code_never_reads_as_a_success(monkeypatch, signals, before):
    """Its exit code is lost, and once that is known its group is not signalled."""

    def collected(pid, queue):
        os.waitpid(pid, 0)
        if before:
            raise ChildProcessError

    monkeypatch.setattr(_child, "_see_exit", collected)

    async def main():
        child = await _child.start("sleep", "0.3")
        code = await child.wait()
        child.stop(kill=True)
        return code, child.returncode

    assert _go(main()) == (255, 255)
    assert len(signals) == (0 if before else 1)


def test_what_it_reads_and_prints_comes_through_whole():
    data = b"x" * 3_000_000

    async def main():
        child = await _child.start("sh", "-c", "cat; echo said >&2", stdin=True)
        return await child.communicate(data, 20)

    assert _go(main()) == (data, b"said\n")


def test_a_program_that_reads_none_of_its_input_still_answers():
    async def main():
        child = await _child.start("sh", "-c", "echo answer", stdin=True)
        return await child.communicate(b"x" * 3_000_000, 20)

    assert _go(main()) == (b"answer\n", b"")


def test_a_timeout_does_not_wait_on_a_process_that_left_the_group(monkeypatch):
    """It holds the output open, and the group's end does not reach it."""
    monkeypatch.setattr(_child, "_DRAIN_S", 0.3)

    async def main():
        child = await _child.start(sys.executable, "-c", _ESCAPES, "stays")
        escaped = int(await child.stdout.readline())
        try:
            began = time.monotonic()
            with pytest.raises(TimeoutError):
                await child.communicate(None, 0.2)
            return time.monotonic() - began, child.returncode
        finally:
            os.kill(escaped, signal.SIGKILL)

    took, code = _go(main())
    assert took < 10 and code == -signal.SIGKILL


@pytest.mark.parametrize("groups", [True, False], ids=["a group", "no groups"])
@pytest.mark.parametrize("data", [b"", b"x" * 3_000_000], ids=["input closed", "input unread"])
def test_a_timeout_closes_every_pipe_a_process_outside_the_group_still_holds(
    monkeypatch, data, groups
):
    monkeypatch.setattr(_child, "_DRAIN_S", 0.2)
    monkeypatch.setattr(_child, "_GROUPS", groups)

    async def main():
        failed = []
        asyncio.get_running_loop().set_exception_handler(lambda loop, said: failed.append(said))
        await (await _child.start("true")).communicate(None, 20)  # what asyncio opens once is open
        await asyncio.sleep(0.05)
        before = _open()
        child = await _child.start(sys.executable, "-c", _ESCAPES, "stays", stdin=True)
        escaped = int(await child.stdout.readline())
        try:
            with pytest.raises(TimeoutError):
                await child.communicate(data, 0.2)
            await asyncio.sleep(0.05)
            after = len(os.listdir("/dev/fd"))
            child.close()  # closing twice is harmless
            await asyncio.sleep(0.05)
            return before, after, failed
        finally:
            os.kill(escaped, signal.SIGKILL)

    before, after, failed = _go(main())
    assert before == after and failed == []


def test_input_closed_with_some_unsent_is_dropped_when_the_program_is_ended(monkeypatch):
    """A process outside the group still holds the reading end, so it could wait there for ever."""
    monkeypatch.setattr(_child, "_DRAIN_S", 0.2)

    async def main():
        before = _open()
        child = await _child.start(sys.executable, "-c", _ESCAPES, "stays", stdin=True)
        escaped = int(await child.stdout.readline())
        try:
            child.stdin.write(b"x" * 3_000_000)
            child.stdin.close()
            await child.end()
            await asyncio.sleep(0.05)
            return before, len(os.listdir("/dev/fd"))
        finally:
            os.kill(escaped, signal.SIGKILL)

    before, after = _go(main())
    assert before == after


@pytest.mark.parametrize("joined", [0, 1, 2])
def test_a_cancelled_start_has_started_nothing_and_holds_no_descriptor(monkeypatch, joined):
    """Cancelled while it connects each of the three pipes in turn."""
    started = []
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: started.append(a))

    async def main():
        loop = asyncio.get_running_loop()
        waiting, left = asyncio.Event(), [joined]

        def held(connect):
            async def slow(*args):
                if not left[0]:
                    waiting.set()
                    await asyncio.Event().wait()
                left[0] -= 1
                return await connect(*args)

            return slow

        loop.connect_read_pipe = held(loop.connect_read_pipe)
        loop.connect_write_pipe = held(loop.connect_write_pipe)
        before = _open()
        start = asyncio.ensure_future(_child.start("true", stdin=True))
        await waiting.wait()
        during = len(os.listdir("/dev/fd"))
        start.cancel()
        await asyncio.wait({start})
        assert start.cancelled()
        await asyncio.sleep(0.05)
        return before, during, len(os.listdir("/dev/fd"))

    before, during, after = _go(main())
    assert started == [] and during > before == after


@pytest.mark.usefixtures("watched")
def test_a_program_that_cannot_start_says_so_and_holds_no_descriptor():
    async def main():
        before = _open()
        with pytest.raises(FileNotFoundError):
            await _child.start("/no/such/program", stdin=True)
        await asyncio.sleep(0.05)
        return before, len(os.listdir("/dev/fd"))

    before, after = _go(main())
    assert before == after


def _refused(signals):
    """A start whose program cannot be watched: refused, and the program ended while its number was
    its own."""

    async def main():
        with pytest.raises(OSError, match="its exit cannot be watched"):
            await _child.start("sleep", "30")

    _go(main())
    ((pid, number, held),) = signals
    assert number == signal.SIGKILL and held and _gone(pid)


@pytest.mark.usefixtures("watched")
def test_a_program_no_thread_can_watch_is_ended_and_refused(monkeypatch, signals):
    def none(self):
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(threading.Thread, "start", none)
    _refused(signals)


def test_a_program_the_system_refuses_to_watch_is_ended_and_refused(monkeypatch, signals):
    class Refuses(_Queue):
        def control(self, changes, most, timeout=None):
            raise OSError(errno.ENOMEM, "no memory")

    _with_kqueue(monkeypatch, Refuses)
    _refused(signals)


@pytest.mark.parametrize("answer", [errno.ESRCH, errno.ENOMEM], ids=["exited", "refused"])
def test_what_a_program_is_watched_with_is_closed(monkeypatch, answer):
    closed = []

    class Answers:
        def control(self, changes, most, timeout=None):
            raise OSError(answer, "answered")

        def close(self):
            closed.append(self)

    _with_kqueue(monkeypatch, Answers)

    async def main():
        try:
            await (await _child.start("true")).end()
        except OSError:
            return "refused"

    assert _go(main()) == ("refused" if answer == errno.ENOMEM else None)
    assert len(closed) == 1


def test_with_no_descriptor_left_to_watch_with_nothing_is_started(monkeypatch):
    started = []
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: started.append(a))

    def none():
        raise OSError(errno.EMFILE, "too many open files")

    _with_kqueue(monkeypatch, none)
    with pytest.raises(OSError, match="too many open files"):
        _go(_child.start("true"))
    assert started == []


def test_without_process_groups_the_program_alone_is_stopped(monkeypatch, signals):
    monkeypatch.setattr(_child, "_GROUPS", False)

    async def main():
        said = await (await _child.start("cat", stdin=True)).communicate(b"in", 20)
        child = await _child.start("sleep", "30")
        with pytest.raises(TimeoutError):
            await child.communicate(None, 0.2)
        ended = await _child.start("sleep", "30")
        ended.stop(kill=False)
        code = await ended.wait()
        await ended.end()
        return said, child.returncode, code

    assert _go(main()) == ((b"in", b""), -signal.SIGKILL, -signal.SIGTERM)
    assert signals == []
