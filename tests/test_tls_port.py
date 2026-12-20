"""HTTPS on the web UI port, with a redirect for plain http:// (tls_port.py)."""

from __future__ import annotations

import http.client
import socket
import ssl
import threading
import time

import pytest
import uvicorn

from deedoop import tls
from deedoop.tls_port import redirect_target, sniffing_protocol


async def _app(scope, receive, send):
    if scope["type"] != "http":
        return
    body = f"scheme={scope['scheme']}".encode()
    await send({"type": "http.response.start", "status": 200,
                "headers": [(b"content-type", b"text/plain"), (b"set-cookie", b"s=1")]})
    await send({"type": "http.response.body", "body": body})


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    d = tmp_path_factory.mktemp("tls")
    cert, key = d / "cert.pem", d / "key.pem"
    tls.make_self_signed(cert, key, ["localhost", "127.0.0.1"])
    port = _free_port()
    config = uvicorn.Config(_app, host="127.0.0.1", port=port, log_level="warning", lifespan="off",
                            http=sniffing_protocol(tls.server_context(cert, key)))
    srv = uvicorn.Server(config)
    t = threading.Thread(target=srv.run, daemon=True)
    t.start()
    for _ in range(100):
        if srv.started:
            break
        time.sleep(0.05)
    yield port
    srv.should_exit = True
    t.join(5)


def _client_ctx() -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


def test_https_still_served(server):
    c = http.client.HTTPSConnection("127.0.0.1", server, context=_client_ctx(), timeout=5)
    c.request("GET", "/")
    r = c.getresponse()
    assert r.status == 200
    assert c.sock.version() in ("TLSv1.2", "TLSv1.3")      # SC8: the server context is used
    assert r.read() == b"scheme=https"      # the app sees HTTPS, so secure cookies stay on


def test_many_https_connections(server):
    """The TLS layer can deliver the request before the handoff: none may be lost."""
    for _ in range(40):
        c = http.client.HTTPSConnection("127.0.0.1", server, context=_client_ctx(), timeout=5)
        c.request("GET", "/")
        assert c.getresponse().read() == b"scheme=https"
        c.close()


def test_plain_http_redirects_to_https(server):
    c = http.client.HTTPConnection("127.0.0.1", server, timeout=5)
    c.request("GET", "/duplicates?x=1", headers={"Host": f"tower.local:{server}"})
    r = c.getresponse()
    assert r.status == 308
    assert r.getheader("Location") == f"https://tower.local:{server}/"
    assert r.getheader("Set-Cookie") is None    # nothing of the app is sent over plain HTTP
    assert b"scheme=" not in r.read()


def test_bad_host_header_falls_back(server):
    with socket.create_connection(("127.0.0.1", server), timeout=5) as s:
        s.sendall(b"GET / HTTP/1.1\r\nHost: evil.example/\"><script>\r\n\r\n")
        data = s.recv(4096)
    assert data.startswith(b"HTTP/1.1 308")
    assert f"Location: https://localhost:{server}/".encode() in data


def test_redirect_target_rules():
    assert redirect_target(b"GET / HTTP/1.1\r\nHost: 192.168.1.5:8080", "x") == "https://192.168.1.5:8080/"
    assert redirect_target(b"GET / HTTP/1.1\r\nhost: [fd00::5]:8080", "x") == "https://[fd00::5]:8080/"
    assert redirect_target(b"GET / HTTP/1.1\r\nHost: a b", "fb:1") == "https://fb:1/"
    assert redirect_target(b"GET / HTTP/1.1", "fb:1") == "https://fb:1/"
    assert redirect_target(b"GET / HTTP/1.1\r\nHost: Tower.Local:8080", "fb:1", ("tower.local",)) == \
        "https://Tower.Local:8080/"
    assert redirect_target(b"GET / HTTP/1.1\r\nHost: [FD00::5]", "fb:1", ("fd00::5",)) == "https://[FD00::5]/"
    assert redirect_target(b"GET / HTTP/1.1\r\nHost: [fd00::5]:8080", "fb:1", ("fd00::5",)) == \
        "https://[fd00::5]:8080/"
    assert redirect_target(b"GET / HTTP/1.1\r\nHost: evil.example", "fb:1", ("tower.local",)) is None
    assert redirect_target(b"GET / HTTP/1.1", "fb:1", ("tower.local",)) is None


def test_disallowed_host_gets_400_not_308(tmp_path):
    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    tls.make_self_signed(cert, key, ["localhost", "127.0.0.1"])
    port = _free_port()
    config = uvicorn.Config(_app, host="127.0.0.1", port=port, log_level="warning", lifespan="off",
                            http=sniffing_protocol(tls.server_context(cert, key), allowed_hosts=("tower.local",)))
    srv = uvicorn.Server(config)
    t = threading.Thread(target=srv.run, daemon=True)
    t.start()
    try:
        for _ in range(100):
            if srv.started:
                break
            time.sleep(0.05)
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        c.request("GET", "/", headers={"Host": "evil.example"})
        r = c.getresponse()
        assert r.status == 400
        c.close()

        c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        c.request("GET", "/", headers={"Host": f"Tower.Local:{port}"})
        r = c.getresponse()
        assert r.status == 308
        assert r.getheader("Location") == f"https://Tower.Local:{port}/"
        c.close()
    finally:
        srv.should_exit = True
        t.join(5)


def test_redirect_protocol_enforces_allowed_hosts():
    import asyncio

    from deedoop.tls_port import _Redirect

    class _FakeTransport:
        def __init__(self) -> None:
            self.written = bytearray()
            self.closed = False

        def is_closing(self) -> bool:
            return self.closed

        def write(self, data: bytes) -> None:
            self.written.extend(data)

        def close(self) -> None:
            self.closed = True

    async def send(raw: bytes, allowed: tuple[str, ...]) -> bytes:
        t = _FakeTransport()
        proto = _Redirect("localhost:8443", allowed)
        proto.connection_made(t)
        proto.data_received(raw)
        proto.connection_lost(None)
        return bytes(t.written)

    bad = asyncio.run(send(b"GET / HTTP/1.1\r\nHost: evil.example\r\n\r\n", ("tower.local", "fd00::5")))
    assert bad.startswith(b"HTTP/1.1 400 Bad Request\r\n") and b"Location:" not in bad

    good = asyncio.run(send(b"GET / HTTP/1.1\r\nHost: [FD00::5]:8443\r\n\r\n", ("tower.local", "fd00::5")))
    assert good.startswith(b"HTTP/1.1 308 Permanent Redirect\r\n")
    assert b"Location: https://[FD00::5]:8443/\r\n" in good
