"""`lionagi.runtime._child` where there are no process groups. Apart from `test_child.py`, which needs
them and is skipped on a system without them: this is the way a program is started there."""

import asyncio
import os
import signal
import sys

import pytest

from lionagi.runtime import _child

_ECHO = "import sys; sys.stdout.write(sys.stdin.read())"
_SLEEP = "import time; time.sleep(30)"


def test_without_process_groups_the_program_alone_is_stopped(monkeypatch):
    signals = []
    monkeypatch.setattr(_child, "_GROUPS", False)
    monkeypatch.setattr(os, "killpg", lambda *sent: signals.append(sent), raising=False)

    async def main():
        echo = await _child.start(sys.executable, "-c", _ECHO, stdin=True)
        said = await echo.communicate(b"in", 20)
        child = await _child.start(sys.executable, "-c", _SLEEP)
        with pytest.raises(TimeoutError):
            await child.communicate(None, 0.2)
        ended = await _child.start(sys.executable, "-c", _SLEEP)
        ended.stop(kill=False)
        code = await ended.wait()
        await ended.end()
        return said, child.returncode, code

    # Windows has one way to stop a program, which makes its exit code 1
    codes = (1, 1) if sys.platform == "win32" else (-signal.SIGKILL, -signal.SIGTERM)
    assert asyncio.run(asyncio.wait_for(main(), 60)) == ((b"in", b""), *codes)
    assert signals == []
