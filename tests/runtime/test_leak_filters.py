"""The filters that let a runtime test, in a run shared with the rest of the suite, pass when a garbage
collection during it finalizes an event loop, a socket, a SQLite connection or a child process
another module left open, in the wording each supported Python gives the warning."""

import ast
import re
from pathlib import Path

import pytest
from _pytest.config import parse_warning_filter

from tests.runtime.conftest import _LEAKED

_ADDRESS = "object at 0x7f8d4a9463e0"
_RUNTIME = Path(__file__).resolve().parents[2] / "lionagi" / "runtime"
# what starts a child process, opens a socket or a pipe, or hands out a descriptor number (from which a
# file is opened by number, the files `_LEAKED` ignores): the modules; the calls whose names are their own;
# and the calls of `os`, whose names (`system`, `pipe`, `open`) other objects share, so they count
# only off `os`, under any name it is imported as, or imported from it
_SPAWNING_MODULES = {
    "subprocess", "multiprocessing", "pty", "concurrent.futures.process",
    "socket", "ssl", "http.client", "httpx", "aiohttp",
}  # fmt: skip
_SPAWNING_CALLS = {
    "create_subprocess_exec", "create_subprocess_shell", "subprocess_exec", "subprocess_shell",
    "connect_read_pipe", "connect_write_pipe", "ProcessPoolExecutor", "fdopen", "fileno",
    "mkstemp",
    "create_connection", "create_server", "create_unix_connection", "create_unix_server",
    "create_datagram_endpoint", "open_connection", "open_unix_connection", "start_server",
    "start_unix_server", "connect_accepted_socket", "sock_connect",
}  # fmt: skip
_OS_CALLS = {
    "fork", "forkpty", "pipe", "pipe2", "popen", "posix_spawn", "posix_spawnp", "system",
    "execv", "execve", "execvp", "execvpe", "spawnv", "spawnve", "spawnvp", "spawnvpe",
    "open", "openpty", "dup", "dup2", "memfd_create", "eventfd",
}  # fmt: skip


def _spawns(source: str) -> list[str]:
    """Each import of a module that starts processes or opens sockets, and each use of a call that
    does, opens a pipe or hands out a descriptor number, in `source`."""
    tree = ast.parse(source)
    os_names = {
        a.asname or a.name
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for a in node.names
        if a.name == "os"
    }
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found += [a.name for a in node.names if a.name in _SPAWNING_MODULES]
        elif isinstance(node, ast.ImportFrom):
            if node.module in _SPAWNING_MODULES:
                found.append(node.module)
            calls = _SPAWNING_CALLS | (_OS_CALLS if node.module == "os" else set())
            found += [a.name for a in node.names if a.name in calls]
        elif isinstance(node, ast.Attribute):
            from_os = isinstance(node.value, ast.Name) and node.value.id in os_names
            if node.attr in _SPAWNING_CALLS or (from_os and node.attr in _OS_CALLS):
                found.append(node.attr)
    return found


def test_the_runtime_starts_no_process_and_holds_no_descriptor_so_such_a_leak_is_another_modules():
    """The child-process, socket and file filters in `_LEAKED` rest on this: were a runtime module to
    start a process, open a socket or a pipe, or open a file by descriptor number, its own leak would be
    ignored with the others. Such a change takes those entries out of `_LEAKED` first.

    `_child` is the one module that does: it starts the programs of the backends and the handlers.
    No other module of the runtime uses it, so no test here runs it; its own are the backends'."""
    # the walk finds what it looks for, under another name too, and an attribute of another object
    # by an `os` name is not it
    assert _spawns("import asyncio\nawait asyncio.create_subprocess_exec('x')\n") == [
        "create_subprocess_exec"
    ]
    assert sorted(_spawns("import os\nos.system('x')\nfrom os import pipe\n")) == ["pipe", "system"]
    assert _spawns("import os as o\no.system('x')\n") == ["system"]
    assert sorted(_spawns("import os\nopen(os.open('p', 0))\nf.fileno()\n")) == ["fileno", "open"]
    assert _spawns("import tempfile\ntempfile.mkstemp()\n") == ["mkstemp"]
    assert _spawns("import socket\nfrom asyncio import open_connection\n") == [
        "socket",
        "open_connection",
    ]
    assert _spawns("run.profile.system.strip()\nself.pipe = None\nstore.open()\n") == []
    assert _spawns("os = Store()\nos.open()\nos.pipe()\n") == []  # `os` not imported is not it
    modules = sorted(_RUNTIME.rglob("*.py"))
    assert _RUNTIME / "__init__.py" in modules, modules  # the runtime was found where it lives
    found = {str(m.relative_to(_RUNTIME)): _spawns(m.read_text()) for m in modules}
    assert found.pop("_child.py")  # the walk sees what it does
    assert {m: f for m, f in found.items() if f} == {}
    others = [m for m in modules if m.name != "_child.py"]
    assert [m.name for m in others if "_child" in m.read_text()] == []


def _ignored(text: str) -> bool:
    for entry in _LEAKED:
        action, message, category, _, _ = parse_warning_filter(entry, escape=False)
        assert action == "ignore" and category is pytest.PytestUnraisableExceptionWarning
        if re.compile(message, re.I).match(text):
            return True
    return False


@pytest.mark.parametrize(
    "text",
    [
        f"Exception ignored in: <sqlite3.Connection {_ADDRESS}>",
        f"Exception ignored while finalizing database connection <sqlite3.Connection {_ADDRESS}>: None",
        "Exception ignored in: <socket.socket fd=-1, family=2, type=1, proto=6>",
        "Exception ignored while finalizing socket <socket.socket fd=18, family=2, type=1, proto=6>: None",
        "Exception ignored in: <function _SelectorTransport.__del__ at 0x7f8d4a9463e0>",
        "Exception ignored while calling deallocator <function _SelectorTransport.__del__ at "
        "0x7f8d4a9463e0>: None",
        "Exception ignored in: <function BaseEventLoop.__del__ at 0x7f8d4a9463e0>",
        "Exception ignored while calling deallocator <function BaseEventLoop.__del__ at "
        "0x7f8d4a9463e0>: None",
        "Exception ignored in: <function BaseSubprocessTransport.__del__ at 0x7f8d955f1220>",
        "Exception ignored while calling deallocator <function BaseSubprocessTransport.__del__ at "
        "0x7f8d955f1220>: None",
        "Exception ignored in: <function _UnixReadPipeTransport.__del__ at 0x7f8d9560f5e0>",
        "Exception ignored while calling deallocator <function _UnixReadPipeTransport.__del__ at "
        "0x7f8d9560f5e0>: None",
        "Exception ignored while calling deallocator <function _UnixWritePipeTransport.__del__ at "
        "0x7f8d9560f5e0>: None",
        "Exception ignored in: <_io.FileIO name=28 mode='rb' closefd=True>",
        "Exception ignored while finalizing file <_io.FileIO name=28 mode='rb' closefd=True>: None",
    ],
    ids=[
        "sqlite",
        "sqlite-3.14",
        "socket",
        "socket-3.14",
        "socket-transport",
        "socket-transport-3.14",
        "event-loop",
        "event-loop-3.14",
        "child-transport",
        "child-transport-3.14",
        "child-pipe",
        "child-pipe-3.14",
        "child-stdin-3.14",
        "pipe-file",
        "pipe-file-3.14",
    ],
)
def test_a_leak_from_another_module_is_ignored_in_each_wording(text):
    assert _ignored(text)


@pytest.mark.parametrize(
    "text",
    [
        "Exception ignored in: <function Actor.__del__ at 0x7f8d4a9463e0>",
        "Exception ignored while finalizing generator <generator object at 0x7f8d4a9463e0>: None",
        "Exception ignored while finalizing database connection <Other object at 0x7f8d4a9463e0>: None",
        "Exception ignored while finalizing socket <Other object at 0x7f8d4a9463e0>: None",
        "Exception ignored while calling deallocator <function Actor.__del__ at 0x7f8d4a9463e0>: None",
        "Exception ignored in: <_io.FileIO name='/tmp/store.db' mode='rb' closefd=True>",
        "Exception ignored while finalizing file <_io.FileIO name='/tmp/store.db' mode='rb' "
        "closefd=True>: None",
    ],
    ids=[
        "own-finalizer",
        "generator",
        "not-a-connection",
        "not-a-socket",
        "own-finalizer-3.14",
        "file-by-path",
        "file-by-path-3.14",
    ],
)
def test_any_other_unraisable_error_is_not_ignored(text):
    assert not _ignored(text)
