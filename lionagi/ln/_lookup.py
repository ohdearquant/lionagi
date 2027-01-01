# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""The addresses of a host, looked up within a time."""

from __future__ import annotations

import ipaddress
import os
import socket
import threading


class _Lookup:
    """One lookup of a name and port, run in a thread of its own; every caller that asks for that
    name and port while it runs waits on this one."""

    def __init__(self, host: str, port: int) -> None:
        self.key = (host, port)
        self.done = threading.Event()
        self.infos: list[tuple] = []
        self.error: Exception | None = None

    def run(self) -> None:
        try:
            self.infos = socket.getaddrinfo(*self.key, type=socket.SOCK_STREAM)
        except Exception as e:  # handed to each caller waiting on it, raised there
            self.error = e
        finally:
            _forget(self)
            self.done.set()


# the lookups running now, one per name and port: a resolver that never answers holds one thread per
# name asked for, never one per caller, and none from a pool other blocking work shares
_LOOKUPS: dict[tuple[str, int], _Lookup] = {}
_LOOKUPS_LOCK = threading.Lock()
# names looked up at once; while this many wait on the resolver, a caller with another name fails at once
_LOOKUPS_MAX = 32


def _forget(lookup: _Lookup) -> None:
    with _LOOKUPS_LOCK:
        if _LOOKUPS.get(lookup.key) is lookup:
            del _LOOKUPS[lookup.key]


def _start_afresh_after_fork() -> None:
    """A forked child has none of its parent's threads: a lookup running at the fork would hold its
    name and a place under `_LOOKUPS_MAX` for good, and a lock held then would stay held."""
    global _LOOKUPS, _LOOKUPS_LOCK
    _LOOKUPS = {}
    _LOOKUPS_LOCK = threading.Lock()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_start_afresh_after_fork)


def lookup(host: str, port: int, seconds: float | None) -> list[tuple]:
    """What `getaddrinfo` answers for *host* and *port*, or `TimeoutError` after *seconds*.

    A lookup cannot be cut short, so it runs in a thread of its own and past *seconds* is left to
    finish there. A caller whose name and port are already being looked up waits on that lookup
    instead of starting another, and while `_LOOKUPS_MAX` lookups are running a caller with any other
    name gets `OSError`. A host given as an address, or one looked up without a limit (`None`), is
    looked up in the calling thread."""
    try:
        ipaddress.ip_address(host)
        literal = True
    except ValueError:
        literal = False
    if literal or seconds is None:
        return socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    with _LOOKUPS_LOCK:
        running = _LOOKUPS.get((host, port))
        if running is None:
            if len(_LOOKUPS) >= _LOOKUPS_MAX:
                raise OSError(f"{_LOOKUPS_MAX} name lookups are already waiting on the resolver")
            running = _LOOKUPS[(host, port)] = _Lookup(host, port)
            try:
                threading.Thread(target=running.run, name="lionagi-lookup", daemon=True).start()
            except BaseException:
                del _LOOKUPS[(host, port)]
                raise
    if not running.done.wait(seconds):
        raise TimeoutError("the deadline passed while the host name was looked up")
    if running.error is not None:
        raise running.error
    return running.infos  # every waiter gets this one list; none of them changes it
