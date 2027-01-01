"""Which hosts a request may go to, by the addresses they resolve to."""

import socket

import pytest

from lionagi.handlers.web import WebError, _public_addresses
from lionagi.ln import is_ssrf_safe

PUBLIC = ["8.8.8.8", "52.84.0.1", "2001:4860:4860::8888"]
PRIVATE = [
    *("10.0.0.1", "10.255.255.255", "172.16.0.1", "172.31.255.255", "192.168.1.1", "100.64.0.1"),
    *("169.254.169.254", "0.0.0.0", "0.0.0.1", "224.0.0.1", "240.0.0.1", "192.0.0.1"),
    *("64:ff9b:1::1", "2001::1", "2002::1", "3fff::1"),
    *("::", "fc00::1", "fdff:ffff::ffff", "fe80::1", "fe80::1%lo0", "ff02::1", "ff0e::1"),
]
LOOPBACK = ["127.0.0.1", "127.255.255.255", "::1"]
# A v6 address that carries a v4 one is judged by that one
CARRIES = ["::ffff:{}", "::{}", "::ffff:0:{}", "64:ff9b::{}"]


@pytest.fixture
def resolves(monkeypatch):
    """Every name resolves to the addresses given, or fails with the error given."""

    def to(*addresses):
        def getaddrinfo(host, port, **_):
            if addresses and isinstance(addresses[0], Exception):
                raise addresses[0]
            return [(0, socket.SOCK_STREAM, 6, "", (address, 0)) for address in addresses]

        monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)

    return to


@pytest.mark.parametrize(
    ("address", "safe", "local"),
    [
        *((address, True, False) for address in PUBLIC),
        *((address, False, False) for address in PRIVATE),
        *((address, False, True) for address in LOOPBACK),
        *((form.format("8.8.8.8"), True, False) for form in CARRIES),
        *((form.format("169.254.169.254"), False, False) for form in CARRIES),
        *((form.format("10.0.0.1"), False, False) for form in CARRIES),
        *((form.format("127.0.0.1"), False, True) for form in CARRIES),
    ],
)
def test_a_host_is_judged_by_the_address_it_resolves_to(resolves, address, safe, local):
    resolves(address)
    assert is_ssrf_safe("some.example") is safe
    assert is_ssrf_safe("localhost", allow_local=True) is local
    # the web tool has the rule once more, and has to agree
    if safe:
        assert _public_addresses("some.example", 443)
    else:
        with pytest.raises(WebError, match="not a public address"):
            _public_addresses("some.example", 443)


def test_one_address_that_is_not_allowed_refuses_the_host(resolves):
    resolves("8.8.8.8", "10.0.0.1")
    assert not is_ssrf_safe("some.example")
    resolves("127.0.0.1", "8.8.8.8")
    assert not is_ssrf_safe("localhost", allow_local=True)


@pytest.mark.parametrize("found", [[], [OSError("no such host")], [UnicodeError()], ["no address"]])
def test_a_host_without_an_address_is_refused(resolves, found):
    resolves(*found)
    assert not is_ssrf_safe("some.example")
    assert not is_ssrf_safe("localhost", allow_local=True)


def test_this_machine_is_local_under_its_plain_names_alone(resolves):
    resolves("127.0.0.1")
    for name in ("localhost", "127.0.0.1", "::1"):
        assert is_ssrf_safe(name, allow_local=True)
    # an owner of a name may let it resolve to this machine, and a spelling is read differently by others
    others = (
        "loopback.example 2130706433 017700000001 0x7f000001 127.1 127.000.000.001 ::ffff:127.0.0.1"
    )
    for name in ("", *others.split()):
        assert not is_ssrf_safe(name, allow_local=True)
    resolves("8.8.8.8")
    assert not is_ssrf_safe("")
