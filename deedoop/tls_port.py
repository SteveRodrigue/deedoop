"""One port for HTTPS, with a redirect for plain ``http://`` (``DEEDOOP_HTTPS=on``).

Unraid's Docker tab opens the template's WebUI link, which says ``http://`` and
cannot follow a variable, and old bookmarks say it too. So when HTTPS is on, the
web UI port looks at the first byte of each connection before anything is read:

- ``0x16`` is a TLS handshake: the connection is upgraded with the server context
  (SC8: TLS 1.2+, ``tls.CIPHERS``) and handed to uvicorn's HTTP protocol, exactly
  as uvicorn's own ``ssl_*`` options would.
- Anything else gets a ``308`` to ``https://<same host and port>/`` and is closed.
  Nothing else is sent over plain HTTP: no page, no cookie, no path from the
  request, and (SC7) the Host header is only used when it is
  a plain host name or address with an optional port.

There is still no HSTS (see ``tls.py``): with a self-signed certificate it would
make the browser warning impossible to pass.
"""

from __future__ import annotations

import asyncio
import logging
import re
import socket
import ssl
from collections.abc import Callable

log = logging.getLogger("deedoop.tls")

TLS_HANDSHAKE = 0x16
FIRST_BYTE_TIMEOUT = 15.0     # seconds a client may stay silent before it is dropped
MAX_REQUEST_HEAD = 8192       # plain HTTP: bytes read looking for the Host header
_HOST = re.compile(r"^(?:[A-Za-z0-9.-]{1,253}|\[[0-9A-Fa-f:.]{2,45}\])(?::[0-9]{1,5})?$")


def _host_name(host: str) -> str:
    """Lowercased hostname or IP from a validated Host header (with optional :port)."""
    h = host.strip().lower()
    if h.startswith("["):
        end = h.find("]")
        return "" if end == -1 else h[1:end]
    return h.split(":", 1)[0]


def redirect_target(head: bytes, fallback_host: str, allowed_hosts: tuple[str, ...] = ()) -> str | None:
    """The https URL for a plain request: its Host header if allowed, else ``fallback_host``.

    When ``allowed_hosts`` is non-empty, returns ``None`` if the Host header is missing,
    malformed, or not in ``allowed_hosts``.
    """
    host = ""
    for line in head.split(b"\r\n")[1:]:
        name, _, value = line.partition(b":")
        if name.strip().lower() == b"host":
            host = value.strip().decode("ascii", "replace")
            break
    if allowed_hosts:
        allowed = {h.strip().lower().strip("[]") for h in allowed_hosts if h.strip()}
        if not _HOST.match(host) or _host_name(host) not in allowed:
            return None
        return f"https://{host}/"
    if not _HOST.match(host):
        host = fallback_host
    return f"https://{host}/"


def redirect_response(location: str) -> bytes:
    body = b"deedoop uses HTTPS on this port.\n"
    return (b"HTTP/1.1 308 Permanent Redirect\r\n"
            b"Location: " + location.encode("ascii") + b"\r\n"
            b"Content-Type: text/plain; charset=utf-8\r\n"
            b"Content-Length: " + str(len(body)).encode() + b"\r\n"
            b"Cache-Control: no-store\r\n"
            b"Connection: close\r\n\r\n" + body)


def bad_request_response() -> bytes:
    body = b"Unknown host name.\n"
    return (b"HTTP/1.1 400 Bad Request\r\n"
            b"Content-Type: text/plain; charset=utf-8\r\n"
            b"Content-Length: " + str(len(body)).encode() + b"\r\n"
            b"Cache-Control: no-store\r\n"
            b"Connection: close\r\n\r\n" + body)


class _Redirect(asyncio.Protocol):
    """Plain HTTP on the HTTPS port: read the request head, answer 308 (or 400), close."""

    def __init__(self, fallback_host: str, allowed_hosts: tuple[str, ...] = ()) -> None:
        self.fallback_host = fallback_host
        self.allowed_hosts = allowed_hosts
        self.buf = b""
        self.transport: asyncio.Transport | None = None
        self.timer: asyncio.TimerHandle | None = None

    def connection_made(self, transport) -> None:  # noqa: ANN001 - asyncio signature
        self.transport = transport
        self.timer = asyncio.get_running_loop().call_later(FIRST_BYTE_TIMEOUT, transport.close)

    def data_received(self, data: bytes) -> None:
        self.buf += data
        if b"\r\n\r\n" in self.buf or len(self.buf) >= MAX_REQUEST_HEAD:
            head = self.buf.split(b"\r\n\r\n", 1)[0][:MAX_REQUEST_HEAD]
            self._answer(redirect_target(head, self.fallback_host, self.allowed_hosts))

    def eof_received(self) -> bool:
        self._answer(redirect_target(self.buf, self.fallback_host, self.allowed_hosts))
        return False

    def _answer(self, location: str | None) -> None:
        if self.transport is None or self.transport.is_closing():
            return
        self.transport.write(bad_request_response() if location is None else redirect_response(location))
        self.transport.close()

    def connection_lost(self, exc) -> None:  # noqa: ANN001 - asyncio signature
        if self.timer is not None:
            self.timer.cancel()


class _Handoff(asyncio.Protocol):
    """Holds what the TLS layer delivers until the HTTP protocol has its transport.

    ``loop.start_tls`` can pass decrypted bytes on before it returns the new
    transport, and uvicorn's protocols need ``connection_made`` first.
    """

    def __init__(self, inner: asyncio.Protocol) -> None:
        self.inner = inner
        self.ready = False
        self.pending: list[tuple[str, tuple]] = []

    def connection_made(self, transport) -> None:  # noqa: ANN001 - asyncio signature
        self.inner.connection_made(transport)
        self.ready = True
        for name, args in self.pending:
            getattr(self.inner, name)(*args)
        self.pending.clear()

    def _call(self, name: str, *args):
        if self.ready:
            return getattr(self.inner, name)(*args)
        self.pending.append((name, args))
        return None

    def data_received(self, data: bytes) -> None:
        self._call("data_received", data)

    def eof_received(self):
        return self._call("eof_received")

    def connection_lost(self, exc) -> None:  # noqa: ANN001 - asyncio signature
        self._call("connection_lost", exc)

    def pause_writing(self) -> None:
        self._call("pause_writing")

    def resume_writing(self) -> None:
        self._call("resume_writing")


def sniffing_protocol(ctx: ssl.SSLContext, inner: Callable[..., asyncio.Protocol] | None = None,
                      allowed_hosts: tuple[str, ...] = ()):
    """A protocol class for ``uvicorn.run(http=...)`` that serves TLS and redirects plain HTTP.

    uvicorn calls it as ``cls(config=..., server_state=..., app_state=..., _loop=...)``.
    ``inner`` is the HTTP protocol that serves the decrypted connection; by default
    the one uvicorn would choose itself.
    """
    tasks: set[asyncio.Task[None]] = set()

    class SniffingProtocol(asyncio.Protocol):
        def __init__(self, *args, **kwargs) -> None:
            self.make_inner = lambda: _inner_class(inner)(*args, **kwargs)
            self.transport: asyncio.Transport | None = None
            self.peer: socket.socket | None = None
            self.timer: asyncio.TimerHandle | None = None

        def connection_made(self, transport) -> None:  # noqa: ANN001 - asyncio signature
            # Pause before the event loop reads anything: the first bytes must stay in
            # the kernel so that the TLS handshake can still read the ClientHello.
            transport.pause_reading()
            self.transport = transport
            raw = transport.get_extra_info("socket")
            if raw is None:
                transport.close()
                return
            self.peer = socket.fromfd(raw.fileno(), raw.family, raw.type)   # a dup, for MSG_PEEK
            self.peer.setblocking(False)
            loop = asyncio.get_running_loop()
            loop.add_reader(self.peer.fileno(), self._peek)
            self.timer = loop.call_later(FIRST_BYTE_TIMEOUT, self._give_up)

        def _stop_watching(self) -> None:
            if self.timer is not None:
                self.timer.cancel()
                self.timer = None
            if self.peer is not None:
                asyncio.get_running_loop().remove_reader(self.peer.fileno())
                self.peer.close()
                self.peer = None

        def _give_up(self) -> None:
            self._stop_watching()
            if self.transport is not None:
                self.transport.close()

        def _peek(self) -> None:
            try:
                first = self.peer.recv(1, socket.MSG_PEEK) if self.peer else b""
            except (BlockingIOError, InterruptedError):
                return
            except OSError:
                first = b""
            self._stop_watching()
            transport = self.transport
            if transport is None or transport.is_closing():
                return
            if not first:
                transport.close()
                return
            if first[0] == TLS_HANDSHAKE:
                task = asyncio.create_task(self._upgrade(transport))
                tasks.add(task)
                task.add_done_callback(tasks.discard)
            else:
                local = transport.get_extra_info("sockname") or ("localhost", 0)
                fallback = f"localhost:{local[1]}" if local[1] else "localhost"
                proto = _Redirect(fallback, allowed_hosts)
                transport.set_protocol(proto)
                proto.connection_made(transport)
                transport.resume_reading()

        async def _upgrade(self, transport) -> None:  # noqa: ANN001 - asyncio transport
            loop = asyncio.get_running_loop()
            app = _Handoff(self.make_inner())
            try:
                tls_transport = await loop.start_tls(transport, app, ctx, server_side=True)
            except (ssl.SSLError, OSError, ConnectionError, TimeoutError) as e:
                log.debug("TLS handshake failed: %s", e)
                transport.close()
                return
            if tls_transport is None:
                transport.close()
                return
            app.connection_made(tls_transport)

        def connection_lost(self, exc) -> None:  # noqa: ANN001 - asyncio signature
            self._stop_watching()

        def data_received(self, data: bytes) -> None:  # pragma: no cover - reading is paused
            pass

    return SniffingProtocol


def _inner_class(inner):
    if inner is not None:
        return inner
    from uvicorn.config import HTTP_PROTOCOLS
    from uvicorn.importer import import_from_string
    return import_from_string(HTTP_PROTOCOLS["auto"])
