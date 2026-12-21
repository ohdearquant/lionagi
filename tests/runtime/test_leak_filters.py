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
# what starts a child process or opens a pipe: the modules; the calls of `asyncio`, whose names
# are their own; and the calls of `os`, whose names (`system`, `pipe`) other objects share, so
# they count only as `os.<name>` or imported from `os`
_SPAWNING_MODULES = {"subprocess", "multiprocessing", "pty", "concurrent.futures.process"}
_SPAWNING_CALLS = {
    "create_subprocess_exec", "create_subprocess_shell", "subprocess_exec", "subprocess_shell",
    "connect_read_pipe", "connect_write_pipe", "ProcessPoolExecutor",
}  # fmt: skip
_OS_CALLS = {
    "fork", "forkpty", "pipe", "pipe2", "popen", "posix_spawn", "posix_spawnp", "system",
    "execv", "execve", "execvp", "execvpe", "spawnv", "spawnve", "spawnvp", "spawnvpe",
}  # fmt: skip


def _spawns(source: str) -> list[str]:
    """Each import of a module that starts processes, and each use of a call that starts one or
    opens a pipe, in `source`."""
    found = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            found += [a.name for a in node.names if a.name in _SPAWNING_MODULES]
        elif isinstance(node, ast.ImportFrom):
            if node.module in _SPAWNING_MODULES:
                found.append(node.module)
            calls = _SPAWNING_CALLS | (_OS_CALLS if node.module == "os" else set())
            found += [a.name for a in node.names if a.name in calls]
        elif isinstance(node, ast.Attribute):
            from_os = isinstance(node.value, ast.Name) and node.value.id == "os"
            if node.attr in _SPAWNING_CALLS or (from_os and node.attr in _OS_CALLS):
                found.append(node.attr)
    return found


def test_the_runtime_starts_no_child_process_so_a_leaked_one_is_always_another_modules():
    """The child-process filters in `_LEAKED` rest on this: were a runtime module to start a
    process or open a pipe, its own leak would be ignored with the others. Such a change takes the
    child-process entries out of `_LEAKED` first."""
    # the walk finds what it looks for, and an attribute of another object by an `os` name is not it
    assert _spawns("import asyncio\nawait asyncio.create_subprocess_exec('x')\n") == [
        "create_subprocess_exec"
    ]
    assert sorted(_spawns("import os\nos.system('x')\nfrom os import pipe\n")) == ["pipe", "system"]
    assert _spawns("run.profile.system.strip()\nself.pipe = None\n") == []
    modules = sorted(_RUNTIME.rglob("*.py"))
    assert len(modules) > 10, modules  # the runtime was found, not an empty folder
    found = {str(m.relative_to(_RUNTIME)): _spawns(m.read_text()) for m in modules}
    assert {m: f for m, f in found.items() if f} == {}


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
        "Exception ignored while calling deallocator <function Actor.__del__ at 0x7f8d4a9463e0>: None",
        "Exception ignored while calling deallocator <function _SelectorTransport.__del__ at "
        "0x7f8d4a9463e0>: None",
        "Exception ignored in: <_io.FileIO name='/tmp/store.db' mode='rb' closefd=True>",
        "Exception ignored while finalizing file <_io.FileIO name='/tmp/store.db' mode='rb' "
        "closefd=True>: None",
    ],
    ids=[
        "own-finalizer",
        "generator",
        "not-a-connection",
        "own-finalizer-3.14",
        "socket-transport-3.14",
        "file-by-path",
        "file-by-path-3.14",
    ],
)
def test_any_other_unraisable_error_is_not_ignored(text):
    assert not _ignored(text)
