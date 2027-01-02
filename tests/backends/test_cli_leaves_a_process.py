"""A CLI that answers, exits, and leaves a process holding its output."""

import asyncio
import os
import time

import pytest

from lionagi.backends import claude_code, codex

pytestmark = pytest.mark.skipif(not hasattr(os, "killpg"), reason="process groups are POSIX")


def _gone(pid: int, within: float = 5.0) -> bool:
    until = time.monotonic() + within
    while time.monotonic() < until:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.02)
    return False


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
        agent = codex.Codex(model="m", cli=str(cli), timeout=20)
        return (await agent._attempt(b"hi", scratch, agent.argv(str(cli), scratch)))[0]

    began = time.monotonic()
    assert asyncio.run(asyncio.wait_for(main(), 30)) == "hello"
    assert time.monotonic() - began < 15
    assert _gone(int((tmp_path / "left").read_text()))
