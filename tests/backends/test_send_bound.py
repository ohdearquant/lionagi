"""A request's timeout bounds everything before the body as a whole: connecting, a proxy's tunnel, the
TLS handshake, sending, and the response's status line and headers. A socket timeout bounds each read
alone, so a server or proxy that sends those a few bytes at a time would hold the worker thread the
request runs on past the request's timeout and the call's deadline. Each server here answers over a
socket pair standing in for the connection, so no case listens on a port."""

from __future__ import annotations

import datetime
import socket
import ssl
import threading
import time
import urllib.error
import urllib.request

import pytest

from lionagi.backends import _transport

_HOST = "api.example.invalid"
_GAP = 0.02  # one byte this often: every read is answered well inside the timeout
_BYTES = 200  # about four seconds of bytes


class _Pair(_transport._BoundSocket):
    """One end of a socket pair standing in for a connected TCP socket. A pair is a local socket,
    which takes no TCP option, so the one `http.client` sets is ignored."""

    def setsockopt(self, *args):
        pass


@pytest.fixture
def server_end(monkeypatch):
    ours, theirs = socket.socketpair()

    def connect(address, timeout, source_address=None):
        sock = _Pair(ours.family, ours.type, ours.proto, ours.detach())
        sock.settimeout(timeout)
        return sock

    monkeypatch.setattr(_transport, "_bound_connection", connect)
    yield theirs
    ours.close()  # nothing, once a connection has taken it
    theirs.close()


def _drip(sock, first: bytes, stop: threading.Event, wrap=None) -> threading.Thread:
    """Serves *sock*: takes the request, sends *first*, then a header line one byte at a time that
    never ends, each byte inside any one read's timeout."""

    def serve():
        conn = sock
        try:
            if wrap is not None:
                conn = wrap(sock)
            conn.recv(65_536)
            conn.sendall(first + b"X-Pad: ")
            for _ in range(_BYTES):
                if stop.wait(_GAP):
                    return
                conn.sendall(b"x")
        except OSError:
            pass
        finally:
            if conn is not sock:
                conn.close()  # the wrapped socket took over the pair's end

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    return thread


def _timed_open(url: str, timeout: float) -> float:
    """How long `_open` took to give up on *url* on the opener the test stood in as `_OPENER`; it must
    give up with `TimeoutError`."""
    req = urllib.request.Request(url, data=b"{}", method="POST")
    t0 = time.monotonic()
    with pytest.raises(TimeoutError):
        try:
            _transport._open(req, timeout)
        except urllib.error.URLError as e:
            raise e.reason from None
    return time.monotonic() - t0


def test_headers_sent_slowly_are_cut_at_the_request_timeout(server_end, monkeypatch):
    monkeypatch.setattr(
        _transport, "_OPENER", _transport._build_opener(urllib.request.ProxyHandler({}))
    )
    stop = threading.Event()
    server = _drip(server_end, b"HTTP/1.1 200 OK\r\n", stop)
    try:
        took = _timed_open(f"http://{_HOST}/v1", 0.3)
    finally:
        stop.set()
        server.join(5)
    assert took < 1.0  # the header alone takes about four seconds


def test_a_tunnel_answered_slowly_is_cut_at_the_request_timeout(server_end, monkeypatch):
    proxies = urllib.request.ProxyHandler({"https": "http://proxy.example.invalid:8080"})
    monkeypatch.setattr(_transport, "_OPENER", _transport._build_opener(proxies))
    stop = threading.Event()
    # the proxy's reply to the tunnel's CONNECT, its header never ending
    server = _drip(server_end, b"HTTP/1.1 200 Connection established\r\n", stop)
    try:
        took = _timed_open(f"https://{_HOST}/v1", 0.3)
    finally:
        stop.set()
        server.join(5)
    assert took < 1.0


def _tls_pair(tmp_path) -> tuple[ssl.SSLContext, ssl.SSLContext]:
    """A server context with a certificate for `_HOST`, and a client context that trusts it."""
    pytest.importorskip("cryptography")
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, _HOST)])
    now = datetime.datetime.now(datetime.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(_HOST)]), critical=False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    pem = cert.public_bytes(serialization.Encoding.PEM)
    cert_file, key_file = tmp_path / "cert.pem", tmp_path / "key.pem"
    cert_file.write_bytes(pem)
    key_file.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    server = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    server.load_cert_chain(cert_file, key_file)
    client = ssl.create_default_context(cadata=pem.decode())
    return server, client


def test_headers_sent_slowly_over_tls_are_cut_at_the_request_timeout(
    server_end, monkeypatch, tmp_path
):
    server_context, client_context = _tls_pair(tmp_path)
    handshakes = []

    class _Checked(ssl.SSLSocket):
        """A socket class of the caller's, checking the peer in its handshake."""

        def do_handshake(self, *args, **kwargs):
            super().do_handshake(*args, **kwargs)
            handshakes.append(self.getpeercert()["subjectAltName"])

    client_context.sslsocket_class = _Checked
    opener = _transport._build_opener(
        urllib.request.ProxyHandler({}), _transport._BoundHTTPSHandler(context=client_context)
    )
    monkeypatch.setattr(_transport, "_OPENER", opener)
    stop = threading.Event()
    wrap = lambda sock: server_context.wrap_socket(sock, server_side=True)  # noqa: E731
    server = _drip(server_end, b"HTTP/1.1 200 OK\r\n", stop, wrap)
    try:
        took = _timed_open(f"https://{_HOST}/v1", 0.5)
    finally:
        stop.set()
        server.join(5)
    assert took < 1.5
    # the caller's own check ran in the handshake, behind the bound socket
    assert handshakes == [(("DNS", _HOST),)]


def test_outside_a_send_a_socket_keeps_its_timeout():
    with _transport._BoundSocket() as sock:
        sock.settimeout(7.0)
        _transport._bound(sock)
        assert sock.gettimeout() == 7.0


def _addresses(n: int) -> list:
    return [
        (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (f"192.0.2.{i}", 443))
        for i in range(1, n + 1)
    ]


@pytest.fixture
def sending():
    def until(seconds: float) -> None:
        _transport._SENDING.ends = time.monotonic() + seconds

    yield until
    _transport._SENDING.ends = None


def test_each_address_is_tried_within_what_is_left_of_the_request(monkeypatch, sending):
    tried = []

    class _Socket(_transport._BoundSocket):
        def connect(self, where):
            tried.append((where, self.gettimeout()))
            if len(tried) == 1:
                raise ConnectionRefusedError("refused")

    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: _addresses(2))
    monkeypatch.setattr(_transport, "_BoundSocket", _Socket)
    sending(5.0)
    with _transport._bound_connection((_HOST, 443), 30.0) as sock:
        assert isinstance(sock, _Socket)
    # the first address refused, the second connected; each was given only what was left
    assert [where for where, _ in tried] == [("192.0.2.1", 443), ("192.0.2.2", 443)]
    assert 0 < tried[1][1] <= tried[0][1] <= 5.0


def test_addresses_that_do_not_answer_end_the_connect_at_the_request_timeout(monkeypatch, sending):
    tried = []

    class _Silent(_transport._BoundSocket):
        def connect(self, where):
            tried.append(where)
            time.sleep(self.gettimeout())  # an address that never answers, until its timeout
            raise TimeoutError("timed out")

    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: _addresses(3))
    monkeypatch.setattr(_transport, "_BoundSocket", _Silent)
    sending(0.3)
    t0 = time.monotonic()
    with pytest.raises(TimeoutError):
        _transport._bound_connection((_HOST, 443), 30.0)
    # one address took the whole timeout, and no other was tried after it
    assert time.monotonic() - t0 < 1.0 and len(tried) == 1


@pytest.fixture
def stalled(monkeypatch):
    """A resolver that answers no lookup until the test releases it; every lookup it was asked for
    is let finish before the next test."""
    release = threading.Event()
    asked = []

    def stall(host, port, *args, **kwargs):
        asked.append((host, port))
        release.wait(10.0)
        return _addresses(1)

    monkeypatch.setattr(socket, "getaddrinfo", stall)
    yield asked, release
    release.set()
    for lookup in list(_transport._LOOKUPS.values()):
        lookup.done.wait(10.0)
    assert not _transport._LOOKUPS


def test_a_slow_name_lookup_is_cut_at_the_request_timeout(stalled, sending):
    sending(0.3)
    t0 = time.monotonic()
    with pytest.raises(TimeoutError):
        _transport._bound_connection((_HOST, 443), 30.0)
    assert time.monotonic() - t0 < 1.0


def test_requests_for_a_name_being_looked_up_wait_on_that_lookup(stalled, sending):
    asked, release = stalled
    for _ in range(3):
        sending(0.1)
        with pytest.raises(TimeoutError):
            _transport._resolve(_HOST, 443, _transport._SENDING.ends)
    # three requests timed out on one lookup, which is still running
    assert asked == [(_HOST, 443)]
    lookup = _transport._LOOKUPS[(_HOST, 443)]
    release.set()
    assert lookup.done.wait(5.0)
    # once it has answered it is forgotten, and the next request looks the name up again
    sending(5.0)
    assert _transport._resolve(_HOST, 443, _transport._SENDING.ends) == _addresses(1)
    assert asked == [(_HOST, 443), (_HOST, 443)]


def test_past_the_most_lookups_at_once_another_name_fails_at_once(stalled, sending, monkeypatch):
    asked, _release = stalled
    monkeypatch.setattr(_transport, "_LOOKUPS_MAX", 2)
    for host in ("a.example.invalid", "b.example.invalid"):
        sending(0.05)
        with pytest.raises(TimeoutError):
            _transport._resolve(host, 443, _transport._SENDING.ends)
    sending(5.0)
    t0 = time.monotonic()
    with pytest.raises(OSError, match="already waiting on the resolver") as caught:
        _transport._resolve("c.example.invalid", 443, _transport._SENDING.ends)
    assert not isinstance(caught.value, TimeoutError)
    assert time.monotonic() - t0 < 1.0
    assert [host for host, _ in asked] == ["a.example.invalid", "b.example.invalid"]
    # a name already being looked up still waits on its lookup rather than failing
    sending(0.05)
    with pytest.raises(TimeoutError):
        _transport._resolve("a.example.invalid", 443, _transport._SENDING.ends)


def test_a_lookup_that_fails_raises_its_error_in_the_request(monkeypatch, sending):
    def refuse(*args, **kwargs):
        raise socket.gaierror(socket.EAI_NONAME, "no such name")

    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    sending(5.0)
    with pytest.raises(socket.gaierror):
        _transport._resolve(_HOST, 443, _transport._SENDING.ends)
    assert not _transport._LOOKUPS


def test_past_the_request_time_nothing_is_looked_up_or_connected(monkeypatch):
    asked = []
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: asked.append(a) or _addresses(1))
    _transport._SENDING.ends = time.monotonic() - 1.0
    try:
        with pytest.raises(TimeoutError):
            _transport._bound_connection((_HOST, 443), 30.0)
    finally:
        _transport._SENDING.ends = None
    assert asked == []


def test_the_backends_open_http_and_https_with_the_bound_handlers():
    kinds = {type(h) for h in _transport._OPENER.handlers}
    assert {_transport._BoundHTTPHandler, _transport._BoundHTTPSHandler} <= kinds
    assert not kinds & {urllib.request.HTTPHandler, urllib.request.HTTPSHandler}


def test_a_tls_connection_wraps_its_socket_as_a_bound_one():
    conn = _transport._BoundHTTPSConnection(_HOST)
    assert conn._create_connection is _transport._bound_connection
    assert conn._context.sslsocket_class is _transport._BoundSSLSocket


def test_a_context_with_its_own_socket_class_keeps_it_behind_the_bound_one():
    class _Pinned(ssl.SSLSocket):
        pass

    context = ssl.create_default_context()
    context.sslsocket_class = _Pinned
    conn = _transport._BoundHTTPSConnection(_HOST, context=context)
    bound = conn._context.sslsocket_class
    assert issubclass(bound, _Pinned) and issubclass(bound, _transport._BoundTLS)
    # made once for the class, and never stacked on itself
    assert _transport._bound_tls(_Pinned) is bound and _transport._bound_tls(bound) is bound


def test_a_bound_handler_for_a_scheme_stands_in_for_the_bound_one():
    class _Own(_transport._BoundHTTPSHandler):
        pass

    for given in (_Own(), _Own):
        kinds = {type(h) for h in _transport._build_opener(given).handlers}
        assert _Own in kinds and _transport._BoundHTTPSHandler not in kinds
        assert _transport._BoundHTTPHandler in kinds


def test_a_handler_for_a_scheme_that_is_not_bound_is_refused():
    # urllib's own handlers open plain connections, so a response sent slowly would outlast the
    # request's timeout; the opener refuses them rather than leave a scheme unbound
    class _Own(urllib.request.HTTPSHandler):
        pass

    for given in (_Own(), _Own, urllib.request.HTTPHandler(), urllib.request.HTTPSHandler):
        with pytest.raises(TypeError, match="unbound by the request's timeout"):
            _transport._build_opener(given)


def test_a_handler_that_opens_connections_itself_is_refused_whatever_its_class():
    # any handler with a `default_open`, `http_open` or `https_open` takes part in opening a request,
    # so one that is no urllib HTTP handler could still open a plain connection ahead of the bound one
    class _Around(urllib.request.BaseHandler):
        handler_order = 100  # ahead of the bound handler's 500

        def https_open(self, req):
            return urllib.request.HTTPSHandler().https_open(req)

    class _Default(urllib.request.BaseHandler):
        def default_open(self, req):
            return None

    class _Also(_transport._BoundHTTPSHandler):  # bound for https, but opening http too
        def http_open(self, req):
            return urllib.request.HTTPHandler().http_open(req)

    class _ProxyThatOpens(urllib.request.ProxyHandler):
        def https_open(self, req):
            return urllib.request.HTTPSHandler().https_open(req)

    late = urllib.request.BaseHandler()
    late.http_open = lambda req: None  # an open set on the instance
    for given in (_Around(), _Around, _Default(), _Also(), _Also, _ProxyThatOpens({}), late):
        with pytest.raises(TypeError, match="unbound by the request's timeout"):
            _transport._build_opener(given)


def test_a_bound_handler_that_replaces_how_it_opens_its_scheme_is_refused():
    # a bound handler's class stands for its open path: urllib's own `<scheme>_open`, handing its
    # connection class to the bound `do_open`. One that replaces either, on its class or on the
    # instance, could open a plain connection while it still looks bound
    class _Opens(_transport._BoundHTTPSHandler):
        handler_order = 100  # ahead of the bound handler's 500

        def https_open(self, req):
            return urllib.request.HTTPSHandler().https_open(req)

    class _DoOpens(_transport._BoundHTTPHandler):
        def do_open(self, http_class, req, **http_conn_args):
            return urllib.request.HTTPHandler.do_open(self, http_class, req, **http_conn_args)

    class _Mixin:
        def do_open(self, http_class, req, **http_conn_args):
            return urllib.request.HTTPHandler.do_open(self, http_class, req, **http_conn_args)

    class _MixedIn(_Mixin, _transport._BoundHTTPSHandler):  # its do_open, ahead in the order
        pass

    late = _transport._BoundHTTPSHandler()
    late.https_open = lambda req: urllib.request.HTTPSHandler().https_open(req)
    later = _transport._BoundHTTPHandler()
    later.do_open = lambda http_class, req, **kw: None
    for given, named in (
        (_Opens(), "https_open"),
        (_Opens, "https_open"),
        (_DoOpens(), "do_open"),
        (_DoOpens, "do_open"),
        (_MixedIn(), "do_open"),
        (late, "https_open"),
        (later, "do_open"),
    ):
        with pytest.raises(
            TypeError, match=rf"opens its connections \({named}\), so they would be unbound"
        ):
            _transport._build_opener(given)

    # one that answers for its own attributes can hand the opener an open its class never shows,
    # bound handler or not
    def _unbound(req):
        return urllib.request.HTTPSHandler().https_open(req)

    class _Answers(_transport._BoundHTTPSHandler):
        def __getattribute__(self, name):
            return _unbound if name == "https_open" else super().__getattribute__(name)

    class _Missing(urllib.request.BaseHandler):
        def __getattr__(self, name):
            if name == "https_open":
                return _unbound
            raise AttributeError(name)

        def __dir__(self):
            return [*super().__dir__(), "https_open"]

    for given, named in (
        (_Answers(), "__getattribute__"),
        (_Answers, "__getattribute__"),
        (_Missing(), "__getattr__, __dir__"),
    ):
        with pytest.raises(TypeError, match=rf"its own attributes \({named}\), so the opener"):
            _transport._build_opener(given)

    # a metaclass answers for the class the checks read, so it can show them urllib's open and the
    # plain lookup while its instances hand the opener another
    class _Shows(type):
        def __getattribute__(cls, name):
            if name == "__getattribute__":
                return object.__getattribute__
            if name == "https_open":
                return urllib.request.HTTPSHandler.https_open
            return super().__getattribute__(name)

    class _Hidden(_transport._BoundHTTPSHandler, metaclass=_Shows):
        def __getattribute__(self, name):
            return _unbound if name == "https_open" else super().__getattribute__(name)

    assert getattr(_Hidden, "__getattribute__") is object.__getattribute__
    assert _Hidden().https_open is _unbound  # what the class shows is not what the opener gets
    for given in (_Hidden(), _Hidden):
        with pytest.raises(TypeError, match=r"made by the metaclass \S*_Shows, which could answer"):
            _transport._build_opener(given)

    # one that keeps its open path may change anything else, and stands in for the bound one
    class _Ordered(_transport._BoundHTTPSHandler):
        handler_order = 400

    kinds = {type(h) for h in _transport._build_opener(_Ordered()).handlers}
    assert _Ordered in kinds and _transport._BoundHTTPSHandler not in kinds
    # a proxy handler's opens for its proxies' schemes only point the request at the proxy
    proxied = urllib.request.ProxyHandler({"https": "http://proxy.invalid:8080"})
    assert hasattr(proxied, "https_open")
    kinds = {type(h) for h in _transport._build_opener(proxied).handlers}
    assert _transport._BoundHTTPSHandler in kinds and _transport._BoundHTTPHandler in kinds
