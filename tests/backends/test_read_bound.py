"""A response is read within the request's timeout as a whole, not one read at a time: a server that
sends a few bytes now and then answers every read, so a per-read timeout never fires and the worker
thread the request runs on would stay past the request's timeout and the call's deadline."""

import http.client
import io
import json
import socket
import threading
import time
import urllib.error
import urllib.request

import pytest

from lionagi.backends import _transport, anthropic, openrouter


class _Drip:
    """A response whose server sends one byte every `gap` seconds: each read is answered, so no read
    times out, and the whole body takes `len(body) * gap` seconds to arrive."""

    headers: dict = {}

    def __init__(self, body: bytes, gap: float) -> None:
        self._body = io.BytesIO(body)
        self._gap = gap

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read1(self, n: int = -1) -> bytes:
        time.sleep(self._gap)
        return self._body.read1(1)

    def read(self, n: int = -1) -> bytes:
        # what one plain read waits for: every byte
        return b"".join(iter(self.read1, b""))

    def close(self) -> None:
        self._body.close()


_BODY = json.dumps({"pad": "x" * 200}).encode()  # about two seconds at one byte every 10 ms
_CUT = r"the response did not arrive in full within 0\.2 s"


def _post(name: str, timeout: float):
    if name == "anthropic":
        return anthropic._post(b"{}", timeout, "made-up-key-01")
    return openrouter._post(b"{}", "sk-or-made-up", timeout)


_ERROR = {"anthropic": anthropic.AnthropicError, "openrouter": openrouter.OpenRouterError}


@pytest.mark.parametrize("name", ["anthropic", "openrouter"])
def test_an_answer_sent_slowly_is_cut_at_the_request_timeout(monkeypatch, name):
    monkeypatch.setattr(_transport, "_open", lambda req, timeout: _Drip(_BODY, 0.01))
    t0 = time.monotonic()
    with pytest.raises(_ERROR[name], match=rf"^request failed: TimeoutError: {_CUT}$"):
        _post(name, 0.2)
    assert time.monotonic() - t0 < 1.0  # the body alone takes about two seconds


@pytest.mark.parametrize("name", ["anthropic", "openrouter"])
def test_a_refusal_whose_body_is_sent_slowly_is_still_that_refusal_cut_at_the_timeout(
    monkeypatch, name
):
    def refuse(req, timeout):
        raise urllib.error.HTTPError(req.full_url, 503, "Unavailable", {}, _Drip(_BODY, 0.01))

    monkeypatch.setattr(_transport, "_open", refuse)
    t0 = time.monotonic()
    with pytest.raises(
        _ERROR[name], match=r"^HTTP 503: \(the body could not be read: TimeoutError\)$"
    ):
        _post(name, 0.2)
    assert time.monotonic() - t0 < 1.0


def test_each_read_waits_no_longer_than_what_is_left_of_the_request():
    waits = []
    with socket.socket() as sock:

        class _Raw:
            _sock = sock

        class _Reader:
            raw = _Raw()

        class _Resp(_Drip):
            fp = _Reader()

            def read1(self, n=-1):
                waits.append(sock.gettimeout())
                return super().read1(n)

        assert _transport._read_by(_Resp(b"abc", 0.01), time.monotonic() + 5.0, 5.0) == b"abc"
    # three bytes and the end, each read's wait cut to the time left, which only falls
    assert len(waits) == 4 and all(w is not None and 0 < w <= 5.0 for w in waits)
    assert waits == sorted(waits, reverse=True)


def test_a_body_that_arrives_in_several_reads_is_returned_whole():
    body = b"y" * (3 * _transport._CHUNK + 7)

    class _Whole:
        def __init__(self):
            self._stream = io.BytesIO(body)
            self.reads = 0

        def read1(self, n=-1):
            self.reads += 1
            return self._stream.read1(n)

    resp = _Whole()
    assert _transport._read_by(resp, time.monotonic() + 5.0, 5.0) == body
    assert resp.reads == 5  # four parts, at most a chunk each, and the empty read that ends it


def test_a_real_response_sent_slowly_over_a_socket_is_cut_at_the_timeout():
    ours, theirs = socket.socketpair()
    stop = threading.Event()

    def server():
        theirs.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 200\r\n\r\n")
        for _ in range(200):
            if stop.wait(0.02):
                return
            theirs.sendall(b"z")

    sender = threading.Thread(target=server, daemon=True)
    sender.start()
    try:
        ours.settimeout(0.3)  # what urllib sets: one read's wait
        resp = http.client.HTTPResponse(ours)
        resp.begin()
        assert _transport._socket(resp) is ours
        refusal = urllib.error.HTTPError("https://x.invalid", 503, "x", resp.headers, resp)
        assert _transport._socket(refusal) is ours
        t0 = time.monotonic()
        with pytest.raises(
            TimeoutError, match=r"^the response did not arrive in full within 0\.3 s$"
        ):
            _transport._read_by(resp, t0 + 0.3, 0.3)
        # every byte came within the read timeout, so only the whole-response bound ended it
        assert time.monotonic() - t0 < 1.0
    finally:
        stop.set()
        sender.join(5)
        ours.close()
        theirs.close()


class _Joined(_transport._BoundSocket):
    """One end of a socket pair, as the connection a request goes out on."""

    def setsockopt(self, *_):  # a pair takes no TCP option
        pass


_FRAMES = {
    "length": b"Content-Length: 11\r\n\r\nhello again",
    "chunks": b"Transfer-Encoding: chunked\r\n\r\n6\r\nhello \r\n5\r\nagain\r\n0\r\n\r\n",
    "close": b"\r\nhello again",
}


@pytest.mark.parametrize("status", [b"200 OK", b"400 Bad Request"])
@pytest.mark.parametrize("framed", list(_FRAMES))
def test_a_response_is_read_whole_on_a_connection_that_closes_with_it(monkeypatch, framed, status):
    # urllib gives its own hold on the socket up once the headers are in, so the last byte closes it
    ours, theirs = socket.socketpair()
    joined = _Joined(ours.family, ours.type, ours.proto, ours.detach())
    monkeypatch.setattr(_transport, "_bound_connection", lambda *_: joined)

    def server():
        said = b""
        while not said.endswith(b"\r\n\r\n{}"):
            said += theirs.recv(65_536)
        theirs.sendall(b"HTTP/1.1 " + status + b"\r\n" + _FRAMES[framed])
        if framed == "close":
            theirs.close()

    sender = threading.Thread(target=server, daemon=True)
    sender.start()
    ends = time.monotonic() + 5.0
    try:
        try:
            resp = _transport._open(urllib.request.Request("http://127.0.0.1:1", b"{}"), 5.0)
        except urllib.error.HTTPError as refusal:
            resp = refusal
        with resp:
            assert resp.status == int(status[:3])
            assert _transport._read_by(resp, ends, 5.0) == b"hello again"
        assert joined.fileno() == -1
    finally:
        sender.join(5)
        theirs.close()


def test_a_recorded_response_reads_from_no_socket():
    assert _transport._socket(io.BytesIO(b"")) is None
    assert _transport._socket(_Drip(b"", 0.0)) is None
