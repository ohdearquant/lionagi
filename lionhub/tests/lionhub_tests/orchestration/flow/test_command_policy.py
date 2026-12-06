# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""The Seatbelt policy a command node runs under (ADR-0069 Amendment 6 H3).

The arms marked ``seatbelt`` start a command under the real policy. They need macOS with
``/usr/bin/sandbox-exec`` able to apply a policy to a child of the test, which a test that
already runs inside a sandbox cannot do; there they are skipped with the reason printed.
"""

from __future__ import annotations

import base64
import socket
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from lionagi._errors import ConfigurationError
from lionhub.orchestration.flow.command import (
    build_command_env,
    make_execution_dirs,
    run_command,
    write_input_file,
)
from lionhub.tools._seatbelt import SANDBOX_EXEC, SeatbeltPolicy, seatbelt_available


@pytest.fixture
def dirs(tmp_path: Path) -> dict[str, Path]:
    base = tmp_path.resolve()
    made = {name: base / name for name in ("workspace", "output", "outside")}
    for path in made.values():
        path.mkdir()
    (base / "commands").mkdir(mode=0o700)
    made.update(make_execution_dirs(base / "commands" / "c" / "1"))
    return made


def _policy(dirs: dict[str, Path], **kwargs) -> SeatbeltPolicy:
    return SeatbeltPolicy.for_command(dirs["workspace"], dirs["output"], dirs["scratch"], **kwargs)


def test_the_command_writes_only_under_its_three_roots(dirs):
    policy = _policy(dirs)
    assert policy.writable_roots == (
        str(dirs["workspace"]),
        str(dirs["output"]),
        str(dirs["scratch"]),
    )
    assert str(Path(tempfile.gettempdir()).resolve()) not in policy.writable_roots
    assert (policy.read_only, policy.read_roots, policy.child_env) == ((), None, ())
    assert (policy.network, policy.pty, policy.keychain) == (False, False, False)
    assert _policy(dirs, network=True).network is True


def test_deny_read_is_resolved_as_for_an_agent(dirs):
    secret = dirs["outside"] / "credentials"
    secret.write_text("x")
    link = dirs["outside"] / "link"
    link.symlink_to(secret)
    policy = _policy(dirs, deny_read=[link])
    assert policy.deny_read == (str(link), str(secret))


@pytest.mark.parametrize(
    ("name", "needle"),
    [
        ("workspace", "is inside the writable root"),
        ("output", "is inside the writable root"),
        ("scratch", "is inside the writable root"),
    ],
)
def test_deny_read_inside_a_root_is_refused_with_no_exemption(dirs, name, needle):
    with pytest.raises(ConfigurationError, match=needle):
        _policy(dirs, deny_read=[dirs[name] / "secret"])


def test_deny_read_holding_a_root_is_refused(dirs):
    with pytest.raises(ConfigurationError, match="the command's directories cannot be made"):
        _policy(dirs, deny_read=[dirs["workspace"].parent])


def _seatbelt_refusal() -> str | None:
    """Why a policy cannot be applied to a child of this test here, or None when it can."""
    if not seatbelt_available():
        return f"needs macOS with {SANDBOX_EXEC}"
    probe = subprocess.run(
        [SANDBOX_EXEC, "-p", "(version 1)\n(allow default)", "--", "/usr/bin/true"],
        capture_output=True,
        text=True,
        timeout=30,
        stdin=subprocess.DEVNULL,
    )
    if probe.returncode != 0:
        detail = (probe.stderr or probe.stdout).strip() or f"exit {probe.returncode}"
        return f"{SANDBOX_EXEC} cannot apply a policy here: {detail}"
    return None


@pytest.fixture
def seatbelt() -> None:
    reason = _seatbelt_refusal()
    if reason is not None:
        pytest.skip(reason)


async def _confined(dirs, argv: list[str], **policy_kwargs) -> dict:
    env = build_command_env(
        {},
        home=str(dirs["home"]),
        tmpdir=str(dirs["tmp"]),
        input_file=str(dirs["input"]),
        output_dir=str(dirs["output"]),
    )
    return await run_command(
        argv,
        cwd=dirs["workspace"],
        env=env,
        deadline_seconds=60,
        sandbox=_policy(dirs, **policy_kwargs),
    )


def _out(result: dict) -> str:
    return base64.b64decode(result["stdout"]).decode()


@pytest.mark.seatbelt
@pytest.mark.asyncio
async def test_a_confined_command_writes_its_roots_and_nothing_else(dirs, seatbelt):
    system_temp = (
        Path(tempfile.gettempdir()).resolve() / f"lionagi-command-{dirs['workspace'].parent.name}"
    )
    targets = {
        "workspace": dirs["workspace"] / "w",
        "output": dirs["output"] / "o",
        "home": dirs["home"] / "h",
        "tmp": dirs["tmp"] / "t",
        "outside": dirs["outside"] / "x",
        "beside-input": dirs["input"].parent / "y",
        "system-temp": system_temp,
    }
    script = "; ".join(
        f"(echo > {path}) 2>/dev/null && echo {name}=written || echo {name}=refused"
        for name, path in targets.items()
    )
    try:
        result = await _confined(dirs, ["/bin/sh", "-c", script])
    finally:
        system_temp.unlink(missing_ok=True)
    assert result["status"] == "completed", result
    assert _out(result).split() == [
        "workspace=written",
        "output=written",
        "home=written",
        "tmp=written",
        "outside=refused",
        "beside-input=refused",
        "system-temp=refused",
    ]


@pytest.mark.seatbelt
@pytest.mark.asyncio
async def test_a_confined_command_reads_its_input_file_and_cannot_change_it(dirs, seatbelt):
    write_input_file(dirs["input"], {"inputs": {}, "results": {"a": {"status": "completed"}}})
    script = (
        'cat "$FLOW_INPUT_FILE"; echo; '
        '(chmod 600 "$FLOW_INPUT_FILE" && echo x > "$FLOW_INPUT_FILE") 2>/dev/null '
        "&& echo changed || echo unchanged"
    )
    result = await _confined(dirs, ["/bin/sh", "-c", script])
    lines = _out(result).splitlines()
    assert lines == ['{"inputs": {}, "results": {"a": {"status": "completed"}}}', "unchanged"]


@pytest.mark.seatbelt
@pytest.mark.asyncio
async def test_a_confined_command_cannot_read_a_denied_path(dirs, seatbelt):
    secret = dirs["outside"] / "credentials"
    secret.write_text("secret-value\n")
    plain = dirs["outside"] / "plain"
    plain.write_text("plain-value\n")
    script = f"cat {plain}; cat {secret} 2>/dev/null || echo denied"
    result = await _confined(dirs, ["/bin/sh", "-c", script], deny_read=[secret])
    assert _out(result).splitlines() == ["plain-value", "denied"]


_CONNECT = (
    "import socket, sys\n"
    "try:\n"
    "    socket.create_connection(('127.0.0.1', int(sys.argv[1])), timeout=5).close()\n"
    "    print('connected')\n"
    "except OSError as exc:\n"
    "    print('refused', exc.errno)\n"
)


@pytest.mark.seatbelt
@pytest.mark.asyncio
@pytest.mark.parametrize("network", [False, True])
async def test_a_confined_command_reaches_the_network_only_when_its_entry_allows(
    dirs, seatbelt, network
):
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        port = server.getsockname()[1]
        result = await _confined(
            dirs,
            [sys.executable, "-I", "-S", "-c", _CONNECT, str(port)],
            network=network,
        )
    assert _out(result).split()[0] == ("connected" if network else "refused"), result
