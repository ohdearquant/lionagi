# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""The daemon reads its bearer from a descriptor, a private file or its environment."""

from __future__ import annotations

import logging
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from lionagi._errors import ConfigurationError
from lionhub.serve.daemon import credential

TOKEN = "synthetic-bearer-7f3a"  # noqa: S105 - a test value
_MARKER = "LIONAGI_TEST_ENVIRONMENT_MARKER"
_LINUX = sys.platform.startswith("linux")


@pytest.fixture(autouse=True)
def marked(monkeypatch: pytest.MonkeyPatch) -> list[bool]:
    """No source set and nothing loaded; each request to go non-dumpable is recorded."""
    for name in (credential.TOKEN_ENV, credential.TOKEN_FD_ENV, credential.TOKEN_FILE_ENV):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(credential, "_loaded", None)
    calls: list[bool] = []
    monkeypatch.setattr(credential, "_mark_non_dumpable", lambda: calls.append(True))
    return calls


def _pipe_holding(data: bytes) -> int:
    read, write = os.pipe()
    os.write(write, data)
    os.close(write)
    return read


def _token_file(directory: Path, data: bytes = TOKEN.encode() + b"\n", mode: int = 0o600) -> Path:
    path = directory / "bearer"
    path.write_bytes(data)
    path.chmod(mode)
    return path


def _refused(match: str) -> str:
    with pytest.raises(ConfigurationError, match=match) as refused:
        credential.load_daemon_token()
    assert TOKEN not in str(refused.value)
    assert credential.daemon_token() is None
    return str(refused.value)


# A descriptor.


def test_a_descriptor_token_is_read_once_and_the_descriptor_closed(monkeypatch, marked):
    fd = _pipe_holding(TOKEN.encode() + b"\n")
    monkeypatch.setenv(credential.TOKEN_FD_ENV, str(fd))
    credential.load_daemon_token()
    assert credential.daemon_token() == TOKEN
    assert credential.TOKEN_ENV not in os.environ
    with pytest.raises(OSError):
        os.fstat(fd)
    assert marked == [True]


def test_a_descriptor_that_is_a_terminal_is_refused(monkeypatch, marked):
    try:
        controller, terminal = os.openpty()
    except OSError:
        pytest.skip("no pseudo-terminal can be opened here")
    try:
        monkeypatch.setenv(credential.TOKEN_FD_ENV, str(terminal))
        _refused("a terminal")
        with pytest.raises(OSError):
            os.fstat(terminal)
    finally:
        os.close(controller)
    assert marked == []


def test_a_descriptor_the_system_reports_as_a_terminal_is_refused_unread(monkeypatch, marked):
    fd = _pipe_holding(TOKEN.encode())
    asked: list[int] = []

    def isatty(number: int) -> bool:
        asked.append(number)
        return True

    monkeypatch.setattr(credential.os, "isatty", isatty)
    monkeypatch.setenv(credential.TOKEN_FD_ENV, str(fd))
    _refused("a terminal")
    assert asked == [fd]
    with pytest.raises(OSError):
        os.fstat(fd)
    assert marked == []


def test_a_descriptor_that_cannot_be_read_is_refused(monkeypatch, tmp_path, marked):
    fd = os.open(tmp_path / "write-only", os.O_WRONLY | os.O_CREAT, 0o600)
    monkeypatch.setenv(credential.TOKEN_FD_ENV, str(fd))
    _refused("cannot be read")
    with pytest.raises(OSError):
        os.fstat(fd)
    assert marked == []


def test_a_descriptor_that_is_not_open_is_refused(monkeypatch):
    fd = os.open(os.devnull, os.O_RDONLY)
    os.close(fd)
    monkeypatch.setenv(credential.TOKEN_FD_ENV, str(fd))
    _refused("not open")


def test_a_directory_descriptor_is_refused(monkeypatch, tmp_path):
    fd = os.open(tmp_path, os.O_RDONLY)
    monkeypatch.setenv(credential.TOKEN_FD_ENV, str(fd))
    _refused("a directory")
    with pytest.raises(OSError):
        os.fstat(fd)


@pytest.mark.parametrize("value", ["3x", " 3", "-1", "+3", "\u0663"])
def test_a_descriptor_value_must_be_a_plain_number(monkeypatch, value):
    monkeypatch.setenv(credential.TOKEN_FD_ENV, value)
    _refused("file descriptor number")


# A file.


def test_a_private_file_token_is_read(monkeypatch, tmp_path, marked):
    monkeypatch.setenv(credential.TOKEN_FILE_ENV, str(_token_file(tmp_path)))
    credential.load_daemon_token()
    assert credential.daemon_token() == TOKEN
    assert marked == [True]


@pytest.mark.skipif(not hasattr(os, "geteuid"), reason="file ownership is not checked here")
@pytest.mark.parametrize("mode", [0o640, 0o604, 0o620])
def test_a_file_other_users_can_reach_is_refused(monkeypatch, tmp_path, mode):
    monkeypatch.setenv(credential.TOKEN_FILE_ENV, str(_token_file(tmp_path, mode=mode)))
    assert f"mode {mode:o}" in _refused("other users may read or write")


def test_a_link_to_the_file_is_refused(monkeypatch, tmp_path):
    link = tmp_path / "link"
    link.symlink_to(_token_file(tmp_path))
    monkeypatch.setenv(credential.TOKEN_FILE_ENV, str(link))
    _refused("symbolic link")


def test_a_file_with_another_hard_link_is_refused(monkeypatch, tmp_path, marked):
    path = _token_file(tmp_path)
    os.link(path, tmp_path / "alias")
    monkeypatch.setenv(credential.TOKEN_FILE_ENV, str(path))
    assert "2 hard links" in _refused("may have no other name")
    assert marked == []


@pytest.mark.parametrize("missing", ["geteuid", "O_NOFOLLOW"])
def test_a_file_is_refused_where_its_owner_and_links_cannot_be_checked(
    monkeypatch, tmp_path, marked, missing
):
    path = _token_file(tmp_path)
    monkeypatch.setenv(credential.TOKEN_FILE_ENV, str(path))
    monkeypatch.delattr(credential.os, missing, raising=False)
    assert credential.TOKEN_FD_ENV in _refused("not supported on this platform")
    assert marked == []


def test_a_relative_file_path_is_refused(monkeypatch, tmp_path):
    _token_file(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(credential.TOKEN_FILE_ENV, "bearer")
    _refused("absolute path")


def test_a_directory_or_a_fifo_is_refused(monkeypatch, tmp_path):
    monkeypatch.setenv(credential.TOKEN_FILE_ENV, str(tmp_path))
    _refused("regular file")
    if hasattr(os, "mkfifo"):
        fifo = tmp_path / "fifo"
        os.mkfifo(fifo, 0o600)
        monkeypatch.setenv(credential.TOKEN_FILE_ENV, str(fifo))
        _refused("regular file")


def test_a_missing_file_is_refused(monkeypatch, tmp_path):
    monkeypatch.setenv(credential.TOKEN_FILE_ENV, str(tmp_path / "absent"))
    _refused("cannot be opened")


# The token's text.


@pytest.mark.parametrize(
    ("data", "match"),
    [
        (b"", "empty"),
        (b"\n", "empty"),
        (b"two words", "whitespace or a control character"),
        (b"two\nlines", "whitespace or a control character"),
        (b"nul\x00inside", "whitespace or a control character"),
        (b"x" * 4097, "more than 4096 bytes"),
        (b"\xff\xfe", "not UTF-8"),
    ],
)
def test_an_unusable_token_is_refused(monkeypatch, tmp_path, data, match):
    monkeypatch.setenv(credential.TOKEN_FILE_ENV, str(_token_file(tmp_path, data)))
    _refused(match)


@pytest.mark.parametrize("ending", [b"", b"\n", b"\r\n"])
def test_one_line_ending_is_not_part_of_the_token(monkeypatch, tmp_path, ending):
    monkeypatch.setenv(
        credential.TOKEN_FILE_ENV, str(_token_file(tmp_path, TOKEN.encode() + ending))
    )
    credential.load_daemon_token()
    assert credential.daemon_token() == TOKEN


def test_a_token_of_the_largest_size_is_read(monkeypatch, tmp_path):
    monkeypatch.setenv(credential.TOKEN_FILE_ENV, str(_token_file(tmp_path, b"x" * 4096)))
    credential.load_daemon_token()
    assert credential.daemon_token() == "x" * 4096


# Sources together, and the environment.


def test_two_sources_are_refused(monkeypatch, tmp_path):
    path = str(_token_file(tmp_path))
    fd = _pipe_holding(TOKEN.encode())
    try:
        monkeypatch.setenv(credential.TOKEN_FD_ENV, str(fd))
        monkeypatch.setenv(credential.TOKEN_FILE_ENV, path)
        _refused("one way")
        monkeypatch.delenv(credential.TOKEN_FILE_ENV)
        monkeypatch.setenv(credential.TOKEN_ENV, TOKEN)
        with pytest.raises(ConfigurationError, match="one way"):
            credential.load_daemon_token()
        monkeypatch.delenv(credential.TOKEN_FD_ENV)
        monkeypatch.setenv(credential.TOKEN_FILE_ENV, path)
        with pytest.raises(ConfigurationError, match="one way"):
            credential.load_daemon_token()
    finally:
        os.close(fd)


@pytest.mark.parametrize("suffix", [" ", "\n", "\r\n", "\tsecond", "\x1f", "\u200b"])
def test_an_invalid_environment_token_is_refused_without_its_value(
    monkeypatch, caplog, marked, suffix
):
    monkeypatch.setenv(credential.TOKEN_ENV, TOKEN + suffix)
    with pytest.raises(ConfigurationError, match=credential.TOKEN_ENV) as refused:
        credential.load_daemon_token()
    assert "whitespace or a control character" in str(refused.value)
    assert TOKEN not in str(refused.value)
    assert TOKEN not in caplog.text
    assert marked == []


def test_an_empty_environment_value_still_means_no_token(monkeypatch, caplog, marked):
    monkeypatch.setenv(credential.TOKEN_ENV, "")
    credential.load_daemon_token()
    assert credential.daemon_token() is None
    assert credential.TOKEN_ENV not in caplog.text
    assert marked == []


def test_the_environment_token_is_read_live_and_warned_about(monkeypatch, caplog, marked):
    monkeypatch.setenv(credential.TOKEN_ENV, TOKEN)
    with caplog.at_level(logging.WARNING, logger=credential.__name__):
        credential.load_daemon_token()
    warned = " ".join(record.getMessage() for record in caplog.records)
    assert credential.TOKEN_FD_ENV in warned
    assert credential.TOKEN_FILE_ENV in warned
    assert TOKEN not in warned
    assert credential.daemon_token() == TOKEN
    monkeypatch.setenv(credential.TOKEN_ENV, "another-synthetic-bearer")
    assert credential.daemon_token() == "another-synthetic-bearer"
    assert marked == []


def test_a_failed_start_keeps_no_earlier_token(monkeypatch, tmp_path):
    monkeypatch.setenv(credential.TOKEN_FILE_ENV, str(_token_file(tmp_path)))
    credential.load_daemon_token()
    assert credential.daemon_token() == TOKEN
    monkeypatch.setenv(credential.TOKEN_FILE_ENV, str(tmp_path / "absent"))
    _refused("cannot be opened")


# What reads the token.


def test_the_token_file_is_denied_to_children(monkeypatch, tmp_path):
    from lionhub.agent import child_sandbox

    home = (tmp_path / "home").resolve()
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("LIONAGI_HOME", str(home / ".lionagi"))
    assert child_sandbox._daemon_token_file() == ()
    path = _token_file(home)
    monkeypatch.setenv(credential.TOKEN_FILE_ENV, str(path))
    assert child_sandbox._daemon_token_file() == ("~/bearer",)
    listed = {
        os.path.realpath(os.path.expanduser(entry))
        for entry in child_sandbox.credential_deny_read()
    }
    assert str(path.resolve()) in listed


def test_the_leg_host_start_and_the_api_use_the_loaded_token(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient

    from lionhub.serve.daemon import leg_host
    from lionhub.serve.daemon.app import create_daemon_app

    def bearer_refused() -> bool:
        return any("no bearer" in reason for reason in leg_host.startup_refusals(host="127.0.0.1"))

    assert bearer_refused()
    monkeypatch.setenv(credential.TOKEN_FILE_ENV, str(_token_file(tmp_path)))
    credential.load_daemon_token()
    assert not bearer_refused()

    client = TestClient(create_daemon_app(), base_url="http://127.0.0.1:8765")
    assert client.get("/api/no-such-route").status_code == 401
    answered = client.get("/api/no-such-route", headers={"Authorization": f"Bearer {TOKEN}"})
    assert answered.status_code != 401


# Another process of the same user, reading the daemon's environment.

_DAEMON = textwrap.dedent(
    """
    import ctypes, sys
    from lionhub.serve.daemon import credential
    credential.load_daemon_token()
    dumpable = -1
    if sys.platform.startswith("linux"):
        dumpable = ctypes.CDLL(None, use_errno=True).prctl(3, 0, 0, 0, 0)
    print(len(credential.daemon_token() or ""), dumpable, flush=True)
    sys.stdin.read()
    """
)


def _start(env: dict[str, str], pass_fds: tuple[int, ...] = ()) -> subprocess.Popen[str]:
    return subprocess.Popen(
        [sys.executable, "-c", _DAEMON],
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        pass_fds=pass_fds,
    )


def _ready(process: subprocess.Popen[str]) -> list[str]:
    line = process.stdout.readline().split()
    if not line:
        process.stdin.close()
        pytest.fail(f"the daemon stand-in did not start: {process.stderr.read()[-2000:]}")
    return line


def _stop(process: subprocess.Popen[str]) -> None:
    process.stdin.close()
    try:
        process.wait(timeout=30)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


def _environment_of(pid: int) -> str:
    """What another process of the same user reads of *pid*'s environment.

    ``/proc/<pid>/environ`` on Linux; on macOS the ``KERN_PROCARGS2`` sysctl, which is what
    ``ps -E`` reads: the arguments and the environment the process was started with.
    """
    if _LINUX:
        return Path(f"/proc/{pid}/environ").read_bytes().decode("utf-8", "replace")
    import ctypes

    libc = ctypes.CDLL(None, use_errno=True)
    argmax = ctypes.c_int(0)
    size = ctypes.c_size_t(ctypes.sizeof(argmax))
    if libc.sysctl((ctypes.c_int * 2)(1, 8), 2, ctypes.byref(argmax), ctypes.byref(size), None, 0):
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))
    buffer = ctypes.create_string_buffer(argmax.value)
    size = ctypes.c_size_t(argmax.value)
    if libc.sysctl((ctypes.c_int * 3)(1, 49, pid), 3, buffer, ctypes.byref(size), None, 0):
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))
    return buffer.raw[: size.value].decode("utf-8", "replace")


@pytest.mark.skipif(
    not (_LINUX or sys.platform == "darwin"),
    reason="no reader of another process's environment on this platform",
)
def test_a_same_user_process_cannot_read_a_descriptor_token_from_the_daemon():
    base = {
        name: value
        for name, value in os.environ.items()
        if name not in (credential.TOKEN_ENV, credential.TOKEN_FD_ENV, credential.TOKEN_FILE_ENV)
    }
    base["PYTHONPATH"] = os.pathsep.join(entry for entry in sys.path if entry)
    base[_MARKER] = "marker-present"

    # The control: the same reader finds a token handed over in the environment.
    legacy = _start({**base, credential.TOKEN_ENV: TOKEN})
    try:
        assert _ready(legacy)[0] == str(len(TOKEN))
        seen = _environment_of(legacy.pid)
        assert "marker-present" in seen, "the reader did not read the process's environment"
        assert TOKEN in seen, "the reader missed a token that is in the environment"
    finally:
        _stop(legacy)

    fd = _pipe_holding(TOKEN.encode())
    try:
        daemon = _start({**base, credential.TOKEN_FD_ENV: str(fd)}, pass_fds=(fd,))
    finally:
        os.close(fd)
    try:
        length, dumpable = _ready(daemon)
        assert length == str(len(TOKEN))
        if _LINUX:
            assert dumpable == "0", "the daemon did not mark itself non-dumpable"
        try:
            seen = _environment_of(daemon.pid)
        except PermissionError:
            # A non-dumpable process's environment is closed to another process of its user.
            assert _LINUX
        else:
            assert "marker-present" in seen, "the reader did not read the process's environment"
            assert TOKEN not in seen, "the token is in the daemon's environment"
    finally:
        _stop(daemon)
