# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""The addresses of a host, looked up within a time."""

from __future__ import annotations

import ipaddress
import os
import socket
import threading

# names one `Lookups` looks up at once; while this many wait on the resolver, a caller with another
# name fails at once
_LOOKUPS_MAX = 32


class _Lookup:
    """One lookup, run in a thread of its own; every caller that asks for its name and port while it
    runs waits on this one."""

    def __init__(self) -> None:
        self.done = threading.Event()
        self.infos: list[tuple] = []
        self.error: Exception | None = None


class Lookups:
    """Looks up hosts for one part of the program, which makes its own: the names a model asks a web tool
    for can wait on the resolver for as long as it takes, and must leave room for a provider's."""

    def __init__(self) -> None:
        self._start_afresh()
        if hasattr(os, "register_at_fork"):
            os.register_at_fork(after_in_child=self._start_afresh)

    def _start_afresh(self) -> None:
        """Also in a forked child, which has none of its parent's threads: a lookup running at the fork
        would hold its name and a place under `_LOOKUPS_MAX` for good, and a lock held then would stay
        held."""
        # the lookups running now, one per name and port: a resolver that never answers holds one thread
        # per name asked for, never one per caller, and none from a pool other blocking work shares
        self.running: dict[tuple[str, int], _Lookup] = {}
        self.lock = threading.Lock()

    def _run(self, key: tuple[str, int], lookup: _Lookup) -> None:
        try:
            lookup.infos = socket.getaddrinfo(*key, type=socket.SOCK_STREAM)
        except Exception as e:  # handed to each caller waiting on it, raised there
            lookup.error = e
        finally:
            with self.lock:
                del self.running[key]
            lookup.done.set()

    def __call__(self, host: str, port: int, seconds: float | None) -> list[tuple]:
        """What `getaddrinfo` answers for *host* and *port*, or `TimeoutError` after *seconds*.

        A lookup cannot be cut short, so it runs in a thread of its own and past *seconds* is left to
        finish there. A caller whose name and port are already being looked up waits on that lookup
        instead of starting another, and while `_LOOKUPS_MAX` lookups are running a caller with any
        other name gets `OSError`. A host given as an address, or one looked up without a limit
        (`None`), is looked up in the calling thread."""
        try:
            ipaddress.ip_address(host)
            literal = True
        except ValueError:
            literal = False
        if literal or seconds is None:
            return socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        key = (host, port)
        with self.lock:
            lookup = self.running.get(key)
            if lookup is None:
                if len(self.running) >= _LOOKUPS_MAX:
                    raise OSError(
                        f"{_LOOKUPS_MAX} name lookups are already waiting on the resolver"
                    )
                lookup = self.running[key] = _Lookup()
                try:
                    threading.Thread(
                        target=self._run, args=(key, lookup), name="lionagi-lookup", daemon=True
                    ).start()
                except BaseException:
                    del self.running[key]
                    raise
        if not lookup.done.wait(seconds):
            raise TimeoutError("the deadline passed while the host name was looked up")
        if lookup.error is not None:
            raise lookup.error
        return lookup.infos  # every waiter gets this one list; none of them changes it
