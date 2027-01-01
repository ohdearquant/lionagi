# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Which hosts a request may go to when a model or a caller names them (CWE-918): those with public addresses only.

The web tool has the same rule, in `lionagi/handlers/web.py`: a handler imports nothing of lionagi but the runtime.
A test compares the two.
"""

from __future__ import annotations

import ipaddress
import socket

_NAT64 = ipaddress.ip_network("64:ff9b::/96")
_TRANSLATED = ipaddress.ip_network("::ffff:0:0:0/96")
# Where the supported interpreters' tables of global addresses disagree. Python 3.11 before 3.11.10
# reads most of 192.0.0.0/24, the local-use translation prefix 64:ff9b:1::/48, 6to4 and 3fff::/20 as
# global and some service ranges inside 2001::/23 as not; current releases read each the other way.
# Every address in these ranges is refused, so a host gets one verdict whichever release runs it.
_DISPUTED = tuple(
    ipaddress.ip_network(n)
    for n in ("192.0.0.0/24", "64:ff9b:1::/48", "2001::/23", "2002::/16", "3fff::/20")
)

# The only names `allow_local` takes. Another spelling of the same address is refused, and so is a name that
# resolves to it, since its owner may let it resolve to something else the next time.
_CANONICAL_LOCAL_HOSTS: frozenset[str] = frozenset({"localhost", "127.0.0.1", "::1"})


def _carried_v4(ip: ipaddress.IPv6Address) -> ipaddress.IPv4Address | None:
    """The IPv4 address a v6 form carries in its low 32 bits, which is where the packet may end up:
    mapped (`::ffff:a.b.c.d`), compatible (`::a.b.c.d`), translated (`::ffff:0:a.b.c.d`) and NAT64
    (`64:ff9b::a.b.c.d`). All but the mapped form read as public whatever they carry."""
    if ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    number = int(ip)
    # `::` and `::1` are themselves, and neither is public
    if 1 < number < 2**32 or ip in _NAT64 or ip in _TRANSLATED:
        return ipaddress.IPv4Address(number & 0xFFFFFFFF)
    return None


def _judged(address: str) -> tuple[ipaddress.IPv4Address | ipaddress.IPv6Address, bool]:
    """The address a packet to `address` may end up at, and whether that one is public."""
    ip = ipaddress.ip_address(address.split("%")[0])
    if isinstance(ip, ipaddress.IPv6Address):
        ip = _carried_v4(ip) or ip
    disputed = any(ip in net for net in _DISPUTED)
    return ip, ip.is_global and not ip.is_multicast and not disputed


def is_ssrf_safe(hostname: str, *, allow_local: bool = False) -> bool:
    """Whether every address `hostname` (a name or an address, not a URL) resolves to is public. With
    `allow_local`: whether it is this machine under one of its plain names."""
    if not hostname or (allow_local and hostname not in _CANONICAL_LOCAL_HOSTS):
        return False
    try:
        infos = socket.getaddrinfo(hostname, None, family=0, type=socket.SOCK_STREAM)
        judged = [_judged(str(info[4][0])) for info in infos]
    except (OSError, ValueError):  # it does not resolve, or it is no name that could
        return False
    return bool(judged) and all(ip.is_loopback if allow_local else ok for ip, ok in judged)
