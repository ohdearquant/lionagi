# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Tests for lionagi.ln._ssrf: is_ssrf_safe and open_url."""

import contextlib
import http.client
import io
import socket
import urllib.error
import urllib.request
from unittest.mock import patch

import pytest

from lionagi.ln import _ssrf
from lionagi.ln._ssrf import is_ssrf_safe


def _mock_getaddrinfo(ip_str: str):
    """Return a getaddrinfo-shaped list for a single IP."""
    family = socket.AF_INET6 if ":" in ip_str else socket.AF_INET
    return [(family, socket.SOCK_STREAM, 6, "", (ip_str, 0))]


@pytest.mark.parametrize(
    "ip",
    [
        "8.8.8.8",  # Google DNS
        "1.1.1.1",  # Cloudflare
        "52.84.0.1",  # AWS CloudFront (public)
        "2001:4860:4860::8888",  # Google IPv6 DNS
    ],
)
def test_public_ips_safe(ip):
    with patch("socket.getaddrinfo", return_value=_mock_getaddrinfo(ip)):
        assert is_ssrf_safe("example.com") is True


@pytest.mark.parametrize(
    "ip",
    [
        "10.0.0.1",  # RFC 1918
        "10.255.255.255",  # RFC 1918 boundary
        "172.16.0.1",  # RFC 1918
        "172.31.255.255",  # RFC 1918 boundary
        "192.168.1.1",  # RFC 1918
        "169.254.169.254",  # AWS IMDS
        "169.254.0.1",  # link-local
        "127.0.0.1",  # loopback
        "127.255.255.255",  # loopback boundary
        "0.0.0.0",  # bind-all exact address (MEDIUM 2 regression)
        "0.0.0.1",  # bind-all range
        "100.64.0.1",  # CGN (RFC 6598)
    ],
)
def test_private_ipv4_blocked(ip):
    with patch("socket.getaddrinfo", return_value=_mock_getaddrinfo(ip)):
        assert is_ssrf_safe("evil.internal") is False


@pytest.mark.parametrize(
    "ip",
    [
        "::1",  # IPv6 loopback
        "fc00::1",  # IPv6 unique local
        "fd00::1",  # IPv6 unique local
        "fdff:ffff:ffff:ffff:ffff:ffff:ffff:ffff",  # boundary
        "fe80::1",  # IPv6 link-local (HIGH 1 regression)
        "ff02::1",  # IPv6 multicast all-nodes (HIGH 1 regression)
        "ff00::1",  # IPv6 multicast range start (HIGH 1 regression)
    ],
)
def test_private_ipv6_blocked(ip):
    with patch("socket.getaddrinfo", return_value=_mock_getaddrinfo(ip)):
        assert is_ssrf_safe("evil.internal") is False


def test_ipv6_link_local_scoped_blocked():
    """fe80::1%lo0 — scoped link-local; getaddrinfo returns unscoped form on most platforms."""
    # Scoped forms ("fe80::1%lo0") cause ipaddress.ip_address to raise ValueError,
    # which the guard's except-ValueError branch handles (fail-closed).
    with patch("socket.getaddrinfo", return_value=_mock_getaddrinfo("fe80::1")):
        assert is_ssrf_safe("link-local.example.com") is False


@pytest.mark.parametrize(
    "ipv4_mapped",
    [
        "::ffff:169.254.169.254",  # AWS IMDS via IPv4-mapped IPv6
        "::ffff:10.0.0.1",  # Private via IPv4-mapped IPv6
        "::ffff:192.168.1.1",  # Private via IPv4-mapped IPv6
        "::ffff:127.0.0.1",  # Loopback via IPv4-mapped IPv6
    ],
)
def test_ipv4_mapped_ipv6_blocked(ipv4_mapped):
    """IPv4-mapped IPv6 must not bypass IPv4 network checks."""
    with patch("socket.getaddrinfo", return_value=_mock_getaddrinfo(ipv4_mapped)):
        assert is_ssrf_safe("rebind.example.com") is False


def test_ipv4_mapped_public_safe():
    """IPv4-mapped public IPv6 should be safe."""
    with patch("socket.getaddrinfo", return_value=_mock_getaddrinfo("::ffff:8.8.8.8")):
        assert is_ssrf_safe("dns.example.com") is True


# 4b. IPv4-compatible IPv6 (::a.b.c.d) — must return False (CWE-918)
# Deprecated form without the 0xffff marker; ipv4_mapped returns None so the
# ::ffff: unmap path does NOT catch it — separate fix required.


@pytest.mark.parametrize(
    "ipv4_compat",
    [
        "::169.254.169.254",  # AWS/GCP IMDS — the live IMDS bypass
        "::10.0.0.1",  # RFC 1918 private via IPv4-compat
        "::192.168.1.1",  # RFC 1918 private via IPv4-compat
        "::127.0.0.1",  # Loopback via IPv4-compat
        "::172.16.0.1",  # RFC 1918 private via IPv4-compat
        "::100.64.0.1",  # CGN (RFC 6598) via IPv4-compat
    ],
)
def test_ipv4_compatible_ipv6_blocked(ipv4_compat):
    """IPv4-compatible IPv6 (::a.b.c.d) must not bypass IPv4 network checks."""
    with patch("socket.getaddrinfo", return_value=_mock_getaddrinfo(ipv4_compat)):
        assert is_ssrf_safe("evil.internal") is False


def test_ipv4_compatible_public_safe():
    """IPv4-compatible IPv6 wrapping a public IP should be safe."""
    with patch("socket.getaddrinfo", return_value=_mock_getaddrinfo("::8.8.8.8")):
        assert is_ssrf_safe("dns.example.com") is True


def test_dns_failure_returns_false():
    with patch("socket.getaddrinfo", side_effect=OSError("NXDOMAIN")):
        assert is_ssrf_safe("nonexistent.example.invalid") is False


def test_empty_hostname_returns_false():
    assert is_ssrf_safe("") is False


def test_any_private_ip_blocks():
    """If getaddrinfo returns both public and private IPs, block."""
    results = [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 0)),
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", 0)),
    ]
    with patch("socket.getaddrinfo", return_value=results):
        assert is_ssrf_safe("mixed.example.com") is False


def test_localhost_blocked():
    """'localhost' resolves to 127.0.0.1 or ::1, both blocked."""
    # Do not mock — use real DNS for this test (localhost is always loopback)
    assert is_ssrf_safe("localhost") is False


class _RecordingOpener:
    """Stands in for the opener that is built without proxy handlers."""

    def __init__(self, calls):
        self._calls = calls

    def open(self, request, timeout):
        self._calls.append((request, timeout))
        return "opened without proxy"


class _RawSocket:
    """Hands ``http.client`` the bytes of one response."""

    def __init__(self, data):
        self._data = data

    def makefile(self, mode="rb", *args, **kwargs):
        return io.BytesIO(self._data)


class _Wire:
    """Stands in for the HTTP connection class, so no socket is opened.

    ``answers`` maps ``"host:port/path"`` to ``(status, location)``; an address that is not
    listed answers 200. Every connection urllib opens and every request it sends is recorded.
    """

    def __init__(self, answers):
        self.answers = answers
        self.connections = []
        self.requests = []

    def install(self, monkeypatch):
        wire = self

        class Connection:
            # urllib reads this class attribute when it builds its HTTP handler.
            debuglevel = 0

            def __init__(self, host, timeout=None, **kwargs):
                self.host = host
                self.sock = None
                self._selector = ""
                wire.connections.append(host)

            def set_debuglevel(self, level):
                pass

            def close(self):
                pass

            def request(self, method, selector, body=None, headers=None, **kwargs):
                self._selector = selector
                wire.requests.append((self.host, selector, dict(headers or {})))

            def getresponse(self):
                status, location = wire.answers.get(f"{self.host}{self._selector}", (200, None))
                reason = http.client.responses.get(status, "Status")
                head = [f"HTTP/1.1 {status} {reason}"]
                if location is not None:
                    head.append(f"Location: {location}")
                head += ["Content-Length: 2", "Connection: close", "", "{}"]
                response = http.client.HTTPResponse(_RawSocket("\r\n".join(head).encode()))
                response.begin()
                return response

        monkeypatch.setattr(http.client, "HTTPConnection", Connection)


_LOOPBACK = "127.0.0.1:8765"
_OTHER = "studio.example.test:9000"
