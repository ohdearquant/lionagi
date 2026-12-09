# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""The Codex prompt travels over the child's stdin, not on the command line.

A whole conversation passed as a single argv element eventually exceeds the OS
limit on total argument length, and the spawn fails with "Argument list too
long" before codex runs at all. These tests pin the two halves of the fix: the
command line no longer carries the prompt, and the prompt still arrives intact
at a child that writes more output than a pipe buffer holds before it reads its
input (the shape that deadlocks if the parent writes stdin to completion before
draining stdout).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import resource
import stat
import sys

import pytest

from lionhub.providers._cli_subprocess import ndjson_from_cli
from lionhub.providers.openai.codex import CODEX_MAX_TURN_INPUT_CHARS, CodexCodeRequest

# Larger than a pipe buffer on every platform we run on (64 KiB on Linux and
# macOS), so both directions genuinely block and a sequential write-then-read
# implementation cannot pass.
PIPE_BUFFER_CEILING = 64 * 1024
PROMPT_SIZE = 8 * PIPE_BUFFER_CEILING
CHILD_STDOUT_PREFILL = 4 * PIPE_BUFFER_CEILING
CHILD_STDERR_PREFILL = 2 * PIPE_BUFFER_CEILING

# Emits more stdout and stderr than the pipes can hold, and only then reads
# stdin, echoing back what it received plus the argv it was given.
ECHO_CHILD = f"""
import hashlib, json, sys

sys.stdout.write(json.dumps({{"type": "prefill", "pad": "p" * {CHILD_STDOUT_PREFILL}}}) + "\\n")
sys.stdout.flush()
sys.stderr.write("e" * {CHILD_STDERR_PREFILL})
sys.stderr.flush()

received = sys.stdin.read()
sys.stdout.write(
    json.dumps(
        {{
            "type": "received",
            "argv": sys.argv[1:],
            "length": len(received),
            "sha256": hashlib.sha256(received.encode()).hexdigest(),
        }}
    )
    + "\\n"
)
sys.stdout.flush()
"""


def _big_prompt() -> str:
    # Distinct content per line so a truncated or reordered delivery cannot
    # coincidentally match the digest.
    lines = []
    while sum(len(x) for x in lines) < PROMPT_SIZE:
        lines.append(f"turn {len(lines)}: " + "conversation text " * 20)
    return "\n".join(lines)


async def _collect(cmd: list[str], prompt: str) -> list[dict]:
    async def run() -> list[dict]:
        return [obj async for obj in ndjson_from_cli(cmd, stdin_data=prompt)]

    # A deadlock must surface as a failure, not as a hung test session.
    return await asyncio.wait_for(run(), timeout=90)


class TestCommandLineNoLongerCarriesThePrompt:
    def test_prompt_absent_from_argv(self, tmp_path):
        prompt = "explain the failure in detail"
        args = CodexCodeRequest(prompt=prompt, repo=tmp_path).as_cmd_args()
        assert prompt not in args
        assert args[-2:] == ["--", "-"], (
            "codex reads instructions from stdin when the prompt argument is "
            "`-`; it stays behind `--` so it is never parsed as a flag"
        )

    def test_argv_length_independent_of_prompt_size(self, tmp_path):
        """The whole point of the change: growing the conversation must not
        grow the command line, which is what ran into ARG_MAX."""
        small = CodexCodeRequest(prompt="hi", repo=tmp_path).as_cmd_args()
        huge = CodexCodeRequest(prompt=_big_prompt(), repo=tmp_path).as_cmd_args()
        assert small == huge

    def test_the_largest_prompt_the_cli_takes_still_builds_a_spawnable_command(self, tmp_path):
        """A prompt bigger than the OS argument-length limit used to make the
        spawn itself fail; the command line built for it now stays tiny. The
        largest prompt the request accepts is the CLI's own turn-input limit,
        which on macOS is the whole argument area, so it could never travel
        as an argument either."""
        arg_max = os.sysconf("SC_ARG_MAX")
        largest = "x" * CODEX_MAX_TURN_INPUT_CHARS
        args = CodexCodeRequest(prompt=largest, repo=tmp_path).as_cmd_args()
        total = sum(len(a) + 1 for a in args)
        assert largest not in args
        assert total < arg_max, f"command line is {total} bytes against a limit of {arg_max}"


class TestPromptArrivesOverStdin:
    @pytest.mark.asyncio
    async def test_large_prompt_reaches_a_child_that_writes_before_it_reads(self, tmp_path):
        """Delivery is verified by digest, not by "stdin was configured": the
        child blocks on a full stdout pipe before it ever reads stdin, so the
        parent must write stdin concurrently with draining stdout."""
        script = tmp_path / "echo_child.py"
        script.write_text(ECHO_CHILD)
        prompt = _big_prompt()

        objs = await _collect([sys.executable, str(script)], prompt)

        received = next(o for o in objs if o.get("type") == "received")
        assert received["length"] == len(prompt)
        assert received["sha256"] == hashlib.sha256(prompt.encode()).hexdigest()

    @pytest.mark.asyncio
    async def test_child_sees_eof_and_exits(self, tmp_path):
        """`codex exec` reads until EOF, so the write end must be closed. A
        child that reads stdin to completion and exits 0 only happens if it
        did; otherwise this hangs until the timeout above."""
        script = tmp_path / "eof_child.py"
        script.write_text(
            "import sys\n"
            "data = sys.stdin.read()\n"
            'sys.stdout.write(\'{"type": "eof", "length": %d}\' % len(data) + "\\n")\n'
        )
        objs = await _collect([sys.executable, str(script)], "prompt body")
        assert objs == [{"type": "eof", "length": len("prompt body")}]

    @pytest.mark.asyncio
    async def test_codex_stream_path_delivers_the_prompt_and_keeps_argv_clean(
        self, tmp_path, monkeypatch
    ):
        """End to end through the codex spawn helper: the prompt arrives on
        stdin and appears nowhere in the arguments the CLI was invoked with."""
        from lionhub.providers.openai import codex as codex_mod

        fake_cli = tmp_path / "fake-codex"
        fake_cli.write_text(f"#!{sys.executable}\n{ECHO_CHILD}")
        fake_cli.chmod(0o755)
        monkeypatch.setattr(codex_mod, "CODEX_CLI", str(fake_cli))

        prompt = _big_prompt()
        request = CodexCodeRequest(prompt=prompt, repo=tmp_path)

        async def run() -> list[dict]:
            return [obj async for obj in codex_mod._ndjson_from_cli(request)]

        objs = await asyncio.wait_for(run(), timeout=90)

        received = next(o for o in objs if o.get("type") == "received")
        assert received["sha256"] == hashlib.sha256(prompt.encode()).hexdigest()
        assert "-" in received["argv"]
        assert not any(prompt in arg for arg in received["argv"])


# Reads the first 1,000 bytes of its input, closes it, and ends the turn cleanly with nothing in
# it, as a CLI that stopped reading its prompt would.
SHORT_READ_CHILD = """
import json, os, sys

os.read(0, 1000)
os.close(0)
sys.stdout.write(
    json.dumps({"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 0}})
    + "\\n"
)
sys.stdout.flush()
"""

# Reads the first 1,000 bytes of its input and ends the turn cleanly, leaving a process it started
# holding its input open and reading nothing, so the write neither finishes nor breaks.
HELD_INPUT_CHILD = """
import json, os, subprocess, sys

os.read(0, 1000)
subprocess.Popen(["/bin/sleep", "8"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
sys.stdout.write(
    json.dumps({"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 0}})
    + "\\n"
)
sys.stdout.flush()
"""

# Larger than a pipe buffer by less than asyncio's default write-buffer high-water mark, so
# under the default mark the remainder stays buffered and drain() returns as if all was sent.
SHORT_OVER_ONE_PIPE = 72_000
# Small enough to fit in the pipe buffer whole, so the write completes into the buffer and
# only the bytes left in the pipe when the CLI exits show that it stopped reading.
INSIDE_ONE_PIPE = 5_000


def _open_pipes() -> set[tuple[int, int]]:
    """Identify every pipe this process holds open, so a leaked one shows as a new member."""
    pipes = set()
    for name in os.listdir("/dev/fd"):
        try:
            st = os.fstat(int(name))
        except OSError:
            continue
        if stat.S_ISFIFO(st.st_mode):
            pipes.add((st.st_dev, st.st_ino))
    return pipes


async def _settled_pipes(expected: set[tuple[int, int]]) -> set[tuple[int, int]]:
    """The open pipes once the loop has run the closes a transport schedules for its next pass.

    A closed transport releases its pipe on a later pass of the loop, so a run that ends by
    raising can reach the caller first. Waits up to a second for *expected*; a pipe that was
    never closed is still open then.
    """
    pipes = _open_pipes()
    for _ in range(100):
        if pipes == expected:
            break
        await asyncio.sleep(0.01)
        pipes = _open_pipes()
    return pipes


def _pipe_capacity() -> int:
    """Count the bytes a fresh pipe accepts before a write would block."""
    read_fd, write_fd = os.pipe()
    try:
        os.set_blocking(write_fd, False)
        written = 0
        chunk = b"x" * 1024
        while True:
            try:
                written += os.write(write_fd, chunk)
            except BlockingIOError:
                return written
    finally:
        os.close(read_fd)
        os.close(write_fd)


class TestAPromptTheCliStoppedReading:
    """A CLI that closes its input before the whole prompt is written to it is reported, so an
    empty turn that follows names the delivery and not only the CLI's stderr."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("size", [INSIDE_ONE_PIPE, SHORT_OVER_ONE_PIPE, PROMPT_SIZE])
    async def test_the_unwritten_prompt_is_reported(self, tmp_path, size):
        script = tmp_path / "short_read_child.py"
        script.write_text(SHORT_READ_CHILD)
        incomplete: list[str] = []

        async def run() -> list[dict]:
            return [
                obj
                async for obj in ndjson_from_cli(
                    [sys.executable, str(script)],
                    stdin_data="x" * size,
                    on_input_incomplete=incomplete.append,
                )
            ]

        objs = await asyncio.wait_for(run(), timeout=60)

        assert [o["type"] for o in objs] == ["turn.completed"]
        assert len(incomplete) == 1, incomplete
        assert f"the whole {size:,}-byte prompt" in incomplete[0]
        assert "did not receive the whole prompt" in incomplete[0]
        # No other process holds the input, so a write still waiting ends when the CLI exits.
        assert "still waiting" not in incomplete[0]

    @pytest.mark.asyncio
    async def test_a_tail_left_in_the_pipe_names_its_size(self, tmp_path):
        if _pipe_capacity() < INSIDE_ONE_PIPE:
            pytest.skip("this system's pipe buffer cannot hold the whole prompt")
        script = tmp_path / "short_read_child.py"
        script.write_text(SHORT_READ_CHILD)
        incomplete: list[str] = []

        async def run() -> list[dict]:
            return [
                obj
                async for obj in ndjson_from_cli(
                    [sys.executable, str(script)],
                    stdin_data="x" * INSIDE_ONE_PIPE,
                    on_input_incomplete=incomplete.append,
                )
            ]

        await asyncio.wait_for(run(), timeout=60)

        assert len(incomplete) == 1, incomplete
        assert f"{INSIDE_ONE_PIPE - 1000:,} bytes were still in its input" in incomplete[0]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("script_text", [SHORT_READ_CHILD, ECHO_CHILD])
    async def test_the_kept_input_pipe_is_closed_when_the_run_ends(self, tmp_path, script_text):
        script = tmp_path / "child.py"
        script.write_text(script_text)
        before = _open_pipes()

        async def run() -> list[dict]:
            return [
                obj
                async for obj in ndjson_from_cli(
                    [sys.executable, str(script)],
                    stdin_data="x" * INSIDE_ONE_PIPE,
                    on_input_incomplete=lambda _sentence: None,
                )
            ]

        await asyncio.wait_for(run(), timeout=60)

        assert await _settled_pipes(before) == before

    @pytest.mark.asyncio
    async def test_the_kept_input_pipe_is_closed_when_the_spawn_callback_fails(self, tmp_path):
        script = tmp_path / "echo_child.py"
        script.write_text(ECHO_CHILD)
        before = _open_pipes()

        def refuse(_spawned) -> None:
            raise RuntimeError("spawn callback refused")

        async def run() -> list[dict]:
            return [
                obj
                async for obj in ndjson_from_cli(
                    [sys.executable, str(script)],
                    stdin_data="x" * INSIDE_ONE_PIPE,
                    on_input_incomplete=lambda _sentence: None,
                    on_spawn=refuse,
                )
            ]

        with pytest.raises(RuntimeError, match="spawn callback refused"):
            await asyncio.wait_for(run(), timeout=60)

        assert await _settled_pipes(before) == before

    @pytest.mark.asyncio
    async def test_a_write_still_waiting_after_the_cli_exits_is_reported(self, tmp_path):
        script = tmp_path / "held_input_child.py"
        script.write_text(HELD_INPUT_CHILD)
        incomplete: list[str] = []

        async def run() -> list[dict]:
            return [
                obj
                async for obj in ndjson_from_cli(
                    [sys.executable, str(script)],
                    stdin_data="x" * PROMPT_SIZE,
                    on_input_incomplete=incomplete.append,
                )
            ]

        objs = await asyncio.wait_for(run(), timeout=60)

        assert [o["type"] for o in objs] == ["turn.completed"]
        assert len(incomplete) == 1, incomplete
        assert "still waiting 2 s after the CLI exited" in incomplete[0]
        assert "did not receive the whole prompt" in incomplete[0]

    @pytest.mark.asyncio
    async def test_a_prompt_read_to_its_end_is_not_reported(self, tmp_path):
        script = tmp_path / "echo_child.py"
        script.write_text(ECHO_CHILD)
        prompt = _big_prompt()
        incomplete: list[str] = []

        async def run() -> list[dict]:
            return [
                obj
                async for obj in ndjson_from_cli(
                    [sys.executable, str(script)],
                    stdin_data=prompt,
                    on_input_incomplete=incomplete.append,
                )
            ]

        objs = await asyncio.wait_for(run(), timeout=90)

        received = next(o for o in objs if o.get("type") == "received")
        assert received["length"] == len(prompt)
        assert incomplete == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize("size", [INSIDE_ONE_PIPE, SHORT_OVER_ONE_PIPE])
    async def test_codex_names_it_in_the_empty_turn_failure(self, tmp_path, monkeypatch, size):
        from lionagi.service.types.stream_chunk import StreamChunk
        from lionhub.providers.openai import codex as codex_mod

        fake_cli = tmp_path / "fake-codex"
        fake_cli.write_text(f"#!{sys.executable}\n{SHORT_READ_CHILD}")
        fake_cli.chmod(0o755)
        monkeypatch.setattr(codex_mod, "CODEX_CLI", str(fake_cli))
        request = CodexCodeRequest(prompt="y" * size, repo=tmp_path)
        chunks: list[StreamChunk] = []

        async def run() -> None:
            async for item in codex_mod.stream_codex_cli(request):
                if isinstance(item, StreamChunk):
                    chunks.append(item)

        await asyncio.wait_for(run(), timeout=90)

        failures = [c for c in chunks if c.metadata.get("empty_turn")]
        assert len(failures) == 1, chunks
        assert f"the whole {size:,}-byte prompt" in failures[0].content
        assert "did not receive the whole prompt" in failures[0].content


class TestOtherProvidersUnchanged:
    """The prompt is still assembled the same way for everyone. Claude Code
    also reads it from stdin; the Gemini CLI provider still takes it on the
    command line."""

    def test_claude_code_no_longer_passes_the_prompt_in_argv(self, tmp_path):
        from lionhub.providers.anthropic.claude_code import ClaudeCodeRequest

        args = ClaudeCodeRequest(prompt="hello there", repo=tmp_path).as_cmd_args()
        assert args[0] == "-p"
        assert not any("hello there" in arg for arg in args)

    def test_gemini_still_passes_the_prompt_in_argv(self, tmp_path):
        from lionhub.providers.google.gemini_code import GeminiCodeRequest

        args = GeminiCodeRequest(prompt="hello there", repo=tmp_path).as_cmd_args()
        assert "hello there" in args

    @pytest.mark.asyncio
    async def test_default_stdin_still_devnull_when_no_data_is_supplied(self, tmp_path):
        """Without stdin_data the child keeps its previous stdin, so a
        provider that never sends input sees an immediately-empty read rather
        than a pipe nobody writes to."""
        script = tmp_path / "no_input_child.py"
        script.write_text(
            "import sys\n"
            'sys.stdout.write(\'{"type": "read", "length": %d}\' % len(sys.stdin.read()) + "\\n")\n'
        )

        async def run() -> list[dict]:
            return [obj async for obj in ndjson_from_cli([sys.executable, str(script)])]

        objs = await asyncio.wait_for(run(), timeout=60)
        assert objs == [{"type": "read", "length": 0}]


def test_prompt_join_still_shared_and_unchanged():
    """The prompt is still built by joining the non-system messages — this
    change is about how it is handed to codex, not how it is assembled."""
    from lionhub.providers._cli_subprocess import validate_message_prompt

    data = validate_message_prompt(
        {
            "messages": [
                {"role": "system", "content": "be brief"},
                {"role": "user", "content": "first"},
                {"role": "assistant", "content": "second"},
            ]
        }
    )
    assert data["prompt"] == "first\nsecond"
    assert data["system_prompt"] == "be brief"


def test_reference_limits_are_what_the_test_assumes():
    """Guard the premise: if a platform ever reports an argument limit smaller
    than the prompt these tests build, the size constants above stop
    exercising the case they were chosen for."""
    assert os.sysconf("SC_ARG_MAX") > PROMPT_SIZE
    assert resource.getpagesize() <= PIPE_BUFFER_CEILING
