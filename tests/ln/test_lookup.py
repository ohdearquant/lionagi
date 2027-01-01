"""A host's addresses, looked up within a time."""

import socket
import threading
import time

import pytest

from lionagi.ln import _lookup
from lionagi.ln._lookup import Lookups

HOST = "api.example.invalid"
lookup = Lookups()
FOUND = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.0.2.1", 443))]


@pytest.fixture
def stalled(monkeypatch):
    """A resolver that answers nothing until it is released; what it was asked for ends with the test."""
    release, asked = threading.Event(), []

    def stall(host, port, **_):
        asked.append(host)
        release.wait(10)
        return FOUND

    monkeypatch.setattr(socket, "getaddrinfo", stall)
    yield asked, release
    release.set()
    for running in list(lookup.running.values()):
        running.done.wait(10)
    assert not lookup.running


def test_callers_of_one_name_wait_on_one_lookup(stalled):
    asked, release = stalled
    for _ in range(3):
        with pytest.raises(TimeoutError, match="deadline passed"):
            lookup(HOST, 443, 0.05)
    assert asked == [HOST]
    running = lookup.running[(HOST, 443)]
    release.set()
    assert running.done.wait(5)
    # once it has answered it is forgotten, and the name is looked up again
    assert lookup(HOST, 443, 5) == FOUND
    assert asked == [HOST, HOST]


def test_past_the_most_lookups_at_once_another_name_fails_at_once(stalled, monkeypatch):
    asked, _ = stalled
    monkeypatch.setattr(_lookup, "_LOOKUPS_MAX", 2)
    for host in ("a.invalid", "b.invalid"):
        with pytest.raises(TimeoutError):
            lookup(host, 443, 0.05)
    began = time.monotonic()
    with pytest.raises(OSError, match="already waiting on the resolver") as caught:
        lookup("c.invalid", 443, 5)
    assert not isinstance(caught.value, TimeoutError) and time.monotonic() - began < 1
    with pytest.raises(TimeoutError):  # one already being looked up is waited on
        lookup("a.invalid", 443, 0.05)
    assert asked == ["a.invalid", "b.invalid"]


def test_names_one_part_waits_for_leave_room_for_another(stalled, monkeypatch):
    _, release = stalled
    monkeypatch.setattr(_lookup, "_LOOKUPS_MAX", 1)
    with pytest.raises(TimeoutError):
        lookup("a.invalid", 443, 0.05)
    with pytest.raises(OSError, match="already waiting"):
        lookup(HOST, 443, 5)
    release.set()
    assert Lookups()(HOST, 443, 5) == FOUND


def test_a_lookup_that_fails_raises_its_error_in_the_caller(monkeypatch):
    def refuse(*_, **__):
        raise socket.gaierror(socket.EAI_NONAME, "no such name")

    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    with pytest.raises(socket.gaierror):
        lookup(HOST, 443, 5)
    assert not lookup.running


@pytest.mark.parametrize(("host", "seconds"), [("192.0.2.1", 5), ("::1", 5), (HOST, None)])
def test_an_address_or_a_lookup_without_a_limit_takes_no_thread(monkeypatch, host, seconds):
    threads = []

    def answer(*_, **__):
        threads.append(threading.current_thread())
        return FOUND

    monkeypatch.setattr(socket, "getaddrinfo", answer)
    assert lookup(host, 443, seconds) == FOUND
    assert threads == [threading.current_thread()]
