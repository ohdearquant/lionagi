"""`is_coro_func`: what gives a coroutine when it is called."""

import gc
import weakref
from functools import partial

import pytest

from lionagi.ln.concurrency import is_coro_func


def _sync(*args):
    pass


async def _async(*args):
    pass


class _Sync:
    __hash__ = None  # what cannot be a key is told apart as well

    def __call__(self, *args):
        pass

    async def other(self):
        pass


class _Async:
    __hash__ = None

    async def __call__(self, *args):
        pass

    def other(self):
        pass


class _OnlySaysSo:
    def __init__(self):
        self.__call__ = _async


def _with_an_async_call_attribute():
    pass


_with_an_async_call_attribute.__call__ = _async


@pytest.mark.parametrize("wrap", [lambda f: f, partial, lambda f: partial(partial(f), 1)])
@pytest.mark.parametrize(
    ("function", "expected"),
    [
        (_sync, False),
        (_async, True),
        (_Sync(), False),
        (_Async(), True),
        (_Sync().other, True),
        (_Async().other, False),
        (_Async, False),  # a class gives an instance
        (_with_an_async_call_attribute, False),  # a call reads the type, not the instance
    ],
)
def test_what_gives_a_coroutine(function, expected, wrap):
    assert is_coro_func(wrap(function)) is expected


def test_what_cannot_be_called_gives_none():
    assert is_coro_func(_OnlySaysSo()) is False


@pytest.mark.parametrize("kind", ["instance", "method", "closure"])
def test_what_was_asked_about_is_not_kept(kind):
    def ask():
        owner = _Async()
        asked = {"instance": owner, "method": owner.other, "closure": lambda: owner}[kind]
        is_coro_func(asked)
        is_coro_func(partial(asked))
        return weakref.ref(owner)

    left = ask()
    gc.collect()
    assert left() is None
