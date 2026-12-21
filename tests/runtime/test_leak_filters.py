"""The filters that let a runtime test, in a run shared with the rest of the suite, pass when a garbage
collection during it finalizes an event loop, a socket, a SQLite connection or a child process
another module left open, in the wording each supported Python gives the warning."""

import re

import pytest
from _pytest.config import parse_warning_filter

from tests.runtime.conftest import _LEAKED

_ADDRESS = "object at 0x7f8d4a9463e0"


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
