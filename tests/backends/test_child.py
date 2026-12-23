"""`lionagi.runtime._child`: a program's process group is ended while its number is still the
program's, whichever of its callers started it, and a start cancelled has started nothing."""

import asyncio
import gc
import os
import signal
import subprocess
import sys
import threading
import time

import pytest

from lionagi.backends import claude_code, codex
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


def test_a_process_left_behind_ends_and_does_not_hold_up_the_exit():
    async def main():
        child = await _child.start("sh", "-c", _LEAVES)
        return child.returncode, *await child.communicate(None, 20)

    before, out, err = _go(main())
    assert before is None and err == b""
    assert _gone(int(out))


def test_a_program_whose_exit_cannot_be_watched_is_still_ended_with_its_group(monkeypatch):
    monkeypatch.setattr(_child, "_see_exit", lambda pid: False)
    test_a_process_left_behind_ends_and_does_not_hold_up_the_exit()


def test_a_program_that_exits_before_it_is_watched_is_seen():
    program = subprocess.Popen(["true"], start_new_session=True)
    time.sleep(0.3)
    seen = []
    watch = threading.Thread(target=lambda: seen.append(_child._see_exit(program.pid)), daemon=True)
    watch.start()
    watch.join(10)
    assert seen == [True] or not (hasattr(os, "waitid") or sys.platform == "darwin")
    assert program.wait() == 0  # it was left to be collected here


@pytest.mark.parametrize("before", [True, False], ids=["before its exit is seen", "after"])
def test_a_program_collected_by_other_code_never_reads_as_a_success(monkeypatch, signals, before):
    """Its exit code is lost, and once that is known its group is not signalled."""

    def collected(pid):
        os.waitpid(pid, 0)
        if before:
            raise ChildProcessError
        return True

    monkeypatch.setattr(_child, "_see_exit", collected)

    async def main():
        child = await _child.start("true")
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


@pytest.mark.parametrize("data", [b"", b"x" * 3_000_000], ids=["input closed", "input unread"])
def test_a_timeout_closes_every_pipe_a_process_outside_the_group_still_holds(monkeypatch, data):
    monkeypatch.setattr(_child, "_DRAIN_S", 0.2)

    async def main():
        failed = []
        asyncio.get_running_loop().set_exception_handler(lambda loop, said: failed.append(said))
        gc.collect()  # else what an earlier test left may be closed during the count
        before = len(os.listdir("/dev/fd"))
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
        gc.collect()  # else what an earlier test left may be closed during the count
        before = len(os.listdir("/dev/fd"))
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
        gc.collect()  # else what an earlier test left may be closed during the count
        before = len(os.listdir("/dev/fd"))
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


def test_a_program_that_cannot_start_says_so_and_holds_no_descriptor():
    async def main():
        gc.collect()  # else what an earlier test left may be closed during the count
        before = len(os.listdir("/dev/fd"))
        with pytest.raises(FileNotFoundError):
            await _child.start("/no/such/program", stdin=True)
        await asyncio.sleep(0.05)
        return before, len(os.listdir("/dev/fd"))

    before, after = _go(main())
    assert before == after


def test_a_program_no_thread_can_watch_is_ended_and_refused(monkeypatch, signals):
    def none(self):
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(threading.Thread, "start", none)

    async def main():
        with pytest.raises(OSError, match="no thread to watch it"):
            await _child.start("sleep", "30")

    _go(main())
    ((pid, number, held),) = signals
    assert number == signal.SIGKILL and held and _gone(pid)


def test_without_process_groups_the_program_alone_is_stopped(monkeypatch, signals):
    monkeypatch.setattr(_child, "_GROUPS", False)

    async def main():
        said = await (await _child.start("cat", stdin=True)).communicate(b"in", 20)
        child = await _child.start("sleep", "30")
        with pytest.raises(TimeoutError):
            await child.communicate(None, 0.2)
        return said, child.returncode

    assert _go(main()) == ((b"in", b""), -signal.SIGKILL)
    assert signals == []


@pytest.mark.parametrize("backend", ["claude", "codex"])
def test_a_cli_that_answers_and_leaves_a_process_behind_is_not_waited_on(tmp_path, backend):
    """The process left behind holds the CLI's output, which was read until the call's timeout."""
    cli = tmp_path / backend
    answer = '{"type":"result","result":"hello","total_cost_usd":0.1}'
    event = '{"type":"item.completed","item":{"type":"agent_message","text":"hello"}}'
    said = answer if backend == "claude" else event
    cli.write_text(
        f"#!/bin/sh\ncat > /dev/null\nsleep 30 &\necho $! > {tmp_path / 'left'}\necho '{said}'\n"
    )
    cli.chmod(0o755)

    async def main():
        if backend == "claude":
            return (await claude_code._exec(str(cli), [], "hi", model=None, timeout=20))[0]
        scratch = tmp_path / "scratch"
        scratch.mkdir()
        return (await codex.Codex(model="m", cli=str(cli), timeout=20)._attempt(b"hi", scratch))[0]

    began = time.monotonic()
    assert _go(main()) == "hello"
    assert time.monotonic() - began < 15
    assert _gone(int((tmp_path / "left").read_text()))
