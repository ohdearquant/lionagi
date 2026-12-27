# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Regression tests: SSRF guard local-address allowlist for loopback providers (e.g. Ollama)."""

from __future__ import annotations

import socket
from unittest.mock import patch

import pytest

from lionagi.ln._ssrf import is_ssrf_safe


def _mock_getaddrinfo(ip_str: str):
    family = socket.AF_INET6 if ":" in ip_str else socket.AF_INET
    return [(family, socket.SOCK_STREAM, 6, "", (ip_str, 0))]


def test_localhost_allowed_with_allow_local():
    """'localhost' passes when allow_local=True (canonical literal)."""
    assert is_ssrf_safe("localhost", allow_local=True) is True


def test_127_0_0_1_allowed_with_allow_local():
    """'127.0.0.1' passes when allow_local=True (canonical literal)."""
    assert is_ssrf_safe("127.0.0.1", allow_local=True) is True


def test_ipv6_loopback_allowed_when_allow_local():
    """'::1' (IPv6 loopback) passes when allow_local=True (canonical literal)."""
    assert is_ssrf_safe("::1", allow_local=True) is True


# 2. DNS rebinding rejection — Invariant A
#    A non-canonical hostname that resolves to 127.0.0.1 must be rejected
#    even with allow_local=True, because the raw hostname check fires first.


def test_dns_rebinding_external_hostname_resolving_to_loopback_rejected():
    """DNS rebinding: evil.example resolving to 127.0.0.1 is rejected with allow_local=True.

    The loopback exemption is gated on the raw hostname string before DNS
    resolution.  An external hostname that happens to resolve to 127.0.0.1
    does NOT qualify as a local endpoint.
    """
    with patch("socket.getaddrinfo", return_value=_mock_getaddrinfo("127.0.0.1")):
        assert is_ssrf_safe("evil.example", allow_local=True) is False


def test_dns_rebinding_totally_local_name_resolving_to_loopback_rejected():
    """DNS rebinding: a name designed to look local but not in canonical set is rejected."""
    with patch("socket.getaddrinfo", return_value=_mock_getaddrinfo("127.0.0.1")):
        assert is_ssrf_safe("totally-local.internal", allow_local=True) is False


def test_dns_rebinding_loopback_label_resolving_to_loopback_rejected():
    """DNS rebinding: 'loopback.example' resolving to 127.0.0.1 is rejected."""
    with patch("socket.getaddrinfo", return_value=_mock_getaddrinfo("127.0.0.1")):
        assert is_ssrf_safe("loopback.example", allow_local=True) is False


# 3. Alternate encodings rejected — Invariant B
#    Non-canonical spellings of the loopback address are not in the canonical
#    set and are therefore rejected before DNS resolution.


@pytest.mark.parametrize(
    "encoding",
    [
        "2130706433",  # decimal integer for 127.0.0.1
        "017700000001",  # octal for 127.0.0.1
        "0x7f000001",  # hex for 127.0.0.1
        "127.1",  # short-form IPv4
        "127.000.000.001",  # zero-padded IPv4
        "::ffff:127.0.0.1",  # IPv4-mapped IPv6 loopback
        "::127.0.0.1",  # IPv4-compatible IPv6 loopback
    ],
)
def test_alternate_loopback_encoding_rejected(encoding):
    """Alternate loopback spellings are rejected with allow_local=True.

    Only the canonical literals (localhost, 127.0.0.1, ::1, [::1]) are
    accepted.  Non-canonical encodings are rejected before DNS resolution,
    regardless of what they resolve to.
    """
    # We do not even need to mock DNS — the raw hostname check fires first.
    assert is_ssrf_safe(encoding, allow_local=True) is False


# 4. Defense in depth: post-resolution loopback verification — Invariant C
#    Even a canonical hostname resolving to a non-loopback IP is rejected.


def test_canonical_hostname_resolving_to_public_ip_rejected():
    """If 'localhost' resolves to a public IP (DNS hijack), reject it.

    A local-mode endpoint pointing at a public IP is not a valid local
    endpoint — the caller declared local intent but the network says otherwise.
    """
    with patch("socket.getaddrinfo", return_value=_mock_getaddrinfo("8.8.8.8")):
        assert is_ssrf_safe("localhost", allow_local=True) is False


def test_canonical_hostname_resolving_to_private_ip_rejected():
    """If 'localhost' resolves to an RFC 1918 IP (DNS hijack), reject it."""
    with patch("socket.getaddrinfo", return_value=_mock_getaddrinfo("10.0.0.1")):
        assert is_ssrf_safe("localhost", allow_local=True) is False


def test_canonical_hostname_resolving_to_imds_rejected():
    """If 'localhost' resolves to the IMDS address (DNS hijack), reject it."""
    with patch("socket.getaddrinfo", return_value=_mock_getaddrinfo("169.254.169.254")):
        assert is_ssrf_safe("localhost", allow_local=True) is False


# 5. Public IPs rejected under allow_local=True — Invariant D
#    allow_local is a loopback-only flag; public targets are not permitted.


@pytest.mark.parametrize(
    "ip",
    [
        "8.8.8.8",
        "1.1.1.1",
        "2001:4860:4860::8888",
    ],
)
def test_public_ip_hostname_rejected_under_allow_local(ip):
    """Public IPs as the hostname are rejected when allow_local=True.

    A public IP literal is not in the canonical loopback allowlist; the raw
    hostname check rejects it before any DNS resolution.
    """
    assert is_ssrf_safe(ip, allow_local=True) is False


@pytest.mark.parametrize(
    "ip",
    [
        "169.254.169.254",  # AWS / GCP IMDS
        "169.254.0.1",  # link-local range
    ],
)
def test_imds_still_blocked_when_allow_local(ip):
    """Link-local / metadata addresses remain blocked even with allow_local=True."""
    with patch("socket.getaddrinfo", return_value=_mock_getaddrinfo(ip)):
        assert is_ssrf_safe("evil.internal", allow_local=True) is False


@pytest.mark.parametrize(
    "ip",
    [
        "10.0.0.1",  # RFC 1918
        "172.16.0.1",  # RFC 1918
        "192.168.1.1",  # RFC 1918
        "100.64.0.1",  # CGN (RFC 6598)
        "fc00::1",  # IPv6 unique local
        "fe80::1",  # IPv6 link-local
        "0.0.0.0",  # bind-all
    ],
)
def test_private_ranges_still_blocked_when_allow_local(ip):
    """RFC 1918, CGN, and IPv6 private ranges remain blocked when allow_local=True."""
    with patch("socket.getaddrinfo", return_value=_mock_getaddrinfo(ip)):
        assert is_ssrf_safe("internal.example", allow_local=True) is False


def test_loopback_blocked_by_default():
    """Without allow_local=True, loopback is blocked (backward-compatible)."""
    with patch("socket.getaddrinfo", return_value=_mock_getaddrinfo("127.0.0.1")):
        assert is_ssrf_safe("localhost") is False
