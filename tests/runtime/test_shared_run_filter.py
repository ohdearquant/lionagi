"""In a run shared with other test files, the runtime's tests ignore the unraisable warning of an
event loop or a socket another module left open, and keep every other unraisable error an error."""

import warnings

import pytest
from _pytest.config import parse_warning_filter

from tests.runtime.conftest import _LEAKED


def _warns(message: str) -> bool:
    """Whether `message`, as pytest words an unraisable error, still fails a runtime test."""
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        for f in _LEAKED:
            warnings.filterwarnings(*parse_warning_filter(f, escape=False))
        try:
            warnings.warn(pytest.PytestUnraisableExceptionWarning(message))
        except pytest.PytestUnraisableExceptionWarning:
            return True
        return False


@pytest.mark.parametrize(
    "obj",
    [
        "<function BaseEventLoop.__del__ at 0x10f3a2e80>",
        "<socket.socket fd=7, family=1, type=1, proto=0>",
        "<function _SelectorTransport.__del__ at 0x10f3a2e80>",
    ],
)
def test_a_loop_or_a_socket_another_module_leaked_is_ignored(obj):
    tb = "\n\nTraceback (most recent call last):\nResourceWarning: unclosed\n"
    assert not _warns(f"Exception ignored in: {obj}{tb}")


@pytest.mark.parametrize(
    "obj",
    [
        "<function Bad.__del__ at 0x10f3a2e80>",
        "<coroutine object run at 0x10f3a2e80>",
    ],
)
def test_any_other_unraisable_error_still_fails(obj):
    assert _warns(f"Exception ignored in: {obj}\n\nTraceback (most recent call last):\n")
