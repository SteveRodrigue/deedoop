"""The web UI's security controls (milestone 6.5).

One guard runs before every route (it is an app-wide FastAPI dependency, so
a new route cannot forget it):

- SC1: a request that is not a GET or HEAD needs a signed-in admin and a
  valid CSRF token (form field ``csrf_token`` or header ``X-CSRF-Token``),
  and its ``Origin``/``Referer``, when sent, must be this site.
- Signed out, with "Signed-out visitors can browse" off, only the sign-in
  page (which shows the scan status), static files and ``/healthz`` load.
- Optional host-name allow-list against DNS rebinding.

:class:`SecurityHeaders` is plain ASGI middleware that adds CSP and friends
to every response and refuses oversized request bodies.
"""

from __future__ import annotations

import base64
import hashlib
import ipaddress
import re
import secrets
import sqlite3
import threading
import time
from collections.abc import Callable
from pathlib import Path
from urllib.parse import quote, urlparse, urlsplit

from fastapi import HTTPException, Request
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import MutableHeaders

from .. import auth, db

SAFE_METHODS = frozenset({"GET", "HEAD"})
# Pages anyone may load, signed in or not, whatever the settings say.
PUBLIC_PATHS = frozenset({"/login", "/first-run", "/healthz", "/favicon.ico"})
PUBLIC_PREFIXES = ("/static/",)
# Non-GET routes that work signed out (they create the session).
SIGNIN_PATHS = frozenset({"/login", "/first-run"})
MAX_BODY = 1 << 20  # forms here are small; nothing uploads files

_LOCAL_PATH = re.compile(r"^/(?:[A-Za-z0-9_.~%?-][^\\]*)?$")


def safe_next(target: str, default: str = "/") -> str:
    """A local path to redirect to: one leading slash, then not a slash or
    backslash (browsers read ``/\\evil.com`` as ``//evil.com``), no control
    characters, no scheme and no host."""
    if not target or len(target) > 2000 or any(ord(ch) < 32 or ord(ch) == 127 for ch in target):
        return default
    if "\\" in target:
        return default
    # Backslashes are refused above; the replace() only lets static analysis
    # (CodeQL) see that none are left before urlparse(), which ignores them.
    target = target.replace("\\", "/")
    parsed = urlparse(target)
    if parsed.netloc or parsed.scheme or not _LOCAL_PATH.match(target):
        return default
    return target


# -- addresses behind proxies ----------------------------------------------------


class Network:
    def __init__(self, trusted: tuple[str, ...]):
        self.nets = []
        for t in trusted:
            try:
                self.nets.append(ipaddress.ip_network(t, strict=False))
            except ValueError:
                pass

    def trusted(self, ip: str) -> bool:
        try:
            a = ipaddress.ip_address(ip)
        except ValueError:
            return False
        return any(a in n for n in self.nets)

    def client_ip(self, request: Request) -> str:
        peer = request.client.host if request.client else ""
        if not self.trusted(peer):
            return peer
        hops = [h.strip() for h in request.headers.get("x-forwarded-for", "").split(",") if h.strip()]
        for h in reversed(hops):  # the rightmost address our proxies did not add
            if not self.trusted(h):
                return h[:64]
        return peer

    def is_https(self, request: Request) -> bool:
        if request.url.scheme == "https":
            return True
        peer = request.client.host if request.client else ""
        return self.trusted(peer) and request.headers.get("x-forwarded-proto", "").lower() == "https"


# -- the guard -------------------------------------------------------------------


def _same_origin(request: Request) -> bool:
    """When the browser says where a request came from, it must be here."""
    host = request.headers.get("host", "")
    origin = request.headers.get("origin")
    if origin is not None:
        return origin != "null" and urlsplit(origin).netloc == host
    referer = request.headers.get("referer")
    if referer is not None:
        return urlsplit(referer).netloc == host
    return True  # no header (old browsers, curl): the CSRF token still applies


def _wants_html(request: Request) -> bool:
    return "hx-request" not in request.headers and "text/html" in request.headers.get("accept", "text/html")


def _to_login(request: Request) -> HTTPException:
    nxt = request.url.path + (f"?{request.url.query}" if request.url.query else "")
    if request.method not in SAFE_METHODS:
        nxt = safe_next(urlsplit(request.headers.get("referer", "")).path or "/")
    if not _wants_html(request):
        return HTTPException(401, "Sign in to do this.")
    where = "/login?next=" + quote(safe_next(nxt), safe="/")
    if request.method not in SAFE_METHODS:
        # A button pressed while signed out (or after the session ended) did nothing: say so.
        where += "&error=" + quote("You are signed out, so that was not done. Sign in, then try again.")
    return HTTPException(303, headers={"Location": where})


LOG_SIGNED_OUT = 20    # security log lines from one signed-out address ...
LOG_WINDOW = 600.0     # ... in this many seconds


class Guard:
    def __init__(self, connect: Callable[[], sqlite3.Connection], network: Network,
                 make_way: Callable[[], None] | None = None):
        self.connect = connect  # the app's connection pool (db.Pool.get)
        self.network = network
        # Stops a compaction of the index before a form writes (compact.py): it
        # holds the write lock, and the form would wait for it.
        self.make_way = make_way
        self._signed_out_events: dict[str, list[float]] = {}
        self._events_lock = threading.Lock()

    def _note_signed_out(self, ip: str) -> bool:
        """Whether a signed-out request from ``ip`` may write a security log line
        now: at most LOG_SIGNED_OUT a window per address, so a flood of foreign
        forms can't push the real sign-in events out of the log or keep the
        write lock busy (issue #88)."""
        now = time.monotonic()
        with self._events_lock:
            if len(self._signed_out_events) > 1000:  # never grows without bound
                self._signed_out_events = {k: v for k, v in self._signed_out_events.items()
                                           if v[0] > now - LOG_WINDOW}
            start, n = self._signed_out_events.get(ip, (now, 0))
            if start <= now - LOG_WINDOW:
                start, n = now, 0
            self._signed_out_events[ip] = [start, n + 1]
            return n < LOG_SIGNED_OUT

    async def __call__(self, request: Request) -> None:
        if self.make_way is not None and request.method not in SAFE_METHODS:
            self.make_way()
        # The checks read and write the index, and SQLite blocks while a scan holds
        # its write lock. In the server's event loop that froze every page at once,
        # even /healthz, for up to a minute (found live after a restart with a scan
        # resuming), so they run in a worker thread; only reading the form awaits.
        need_token = await run_in_threadpool(self._before_token, request)
        if not need_token:
            return
        token = request.headers.get("x-csrf-token")
        if token is None and request.headers.get("content-type", "").startswith(
                ("application/x-www-form-urlencoded", "multipart/form-data")):
            token = (await request.form()).get("csrf_token")
        await run_in_threadpool(self._check_token, request, token)

    def _before_token(self, request: Request) -> bool:
        """Session, host and origin checks. True when the request still needs its CSRF token checked."""
        conn = self.connect()
        try:
            sess = auth.load_session(conn, request.cookies.get(auth.COOKIE))
            settings = db.get_settings(conn)
            request.state.session = sess
            request.state.public_view = bool(settings["public_view"])
            request.state.client_ip = ip = self.network.client_ip(request)
            path = request.url.path

            hosts = [h.lower() for h in settings["allowed_hosts"]]
            if hosts and path != "/healthz":
                host = request.headers.get("host", "").rsplit(":", 1)[0].strip("[]").lower()
                if host not in hosts:
                    raise HTTPException(400, "Unknown host name. Add it under Setup > Access.")

            if request.method in SAFE_METHODS:
                if sess is None and not request.state.public_view and not _public(path):
                    raise _to_login(request)
                return False

            if not _same_origin(request):
                if sess is not None or self._note_signed_out(ip):
                    auth.event(conn, "csrf", sess.username if sess else "", ip, f"{request.method} {path}: other origin")
                raise HTTPException(403, "This form came from another site, so deedoop refused it.")
            if path in SIGNIN_PATHS:
                return False
            if sess is None:
                raise _to_login(request)
            return True
        finally:
            conn.close()

    def _check_token(self, request: Request, token: object) -> None:
        sess, ip, path = request.state.session, request.state.client_ip, request.url.path
        conn = self.connect()
        try:
            if not isinstance(token, str) or not secrets.compare_digest(token, sess.csrf):
                auth.event(conn, "csrf", sess.username, ip, f"{request.method} {path}: bad or missing token")
                raise HTTPException(403, "This form has expired. Go back, reload the page and try again.")
            auth.event(conn, "change", sess.username, ip, f"{request.method} {path}")
        finally:
            conn.close()


def _public(path: str) -> bool:
    return path in PUBLIC_PATHS or path.startswith(PUBLIC_PREFIXES)


# -- headers ---------------------------------------------------------------------


def inline_script_hashes(template: Path) -> list[str]:
    """CSP hashes of the inline ``<script>`` blocks of a template (the theme
    snippet in base.html). Computed at start, so editing the snippet cannot
    silently break or weaken the policy."""
    text = template.read_text(encoding="utf-8")
    out = []
    for body in re.findall(r"<script>(.*?)</script\s*>", text, flags=re.S | re.I):
        out.append("'sha256-" + base64.b64encode(hashlib.sha256(body.encode()).digest()).decode() + "'")
    return out


def content_security_policy(script_hashes: list[str]) -> str:
    return "; ".join([
        "default-src 'self'",
        "script-src 'self' " + " ".join(script_hashes),
        "style-src 'self' 'unsafe-inline'",  # style="" attributes in templates
        "img-src 'self' data:",
        "connect-src 'self'",
        "form-action 'self'",
        "frame-ancestors 'none'",
        "base-uri 'none'",
        "object-src 'none'",
    ]).strip()


class SecurityHeaders:
    def __init__(self, app, csp: str):
        self.app = app
        self.headers = {
            "content-security-policy": csp,
            "x-frame-options": "DENY",
            "x-content-type-options": "nosniff",
            "referrer-policy": "same-origin",
            "permissions-policy": "camera=(), microphone=(), geolocation=()",
            "cross-origin-opener-policy": "same-origin",
        }

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        for k, v in scope.get("headers", []):
            if k == b"content-length" and v.isdigit() and int(v) > MAX_BODY:
                await _too_large(send)
                return
        # A chunked body has no length up front: count it as it arrives, so it
        # can't fill the memory either (issue #87).
        state = {"read": 0, "too_large": False, "started": False}

        async def limited_receive():
            msg = await receive()
            if msg["type"] == "http.request":
                state["read"] += len(msg.get("body", b""))
                if state["read"] > MAX_BODY:
                    state["too_large"] = True
                    if not state["started"]:
                        state["started"] = True
                        await _too_large(send)
                    return {"type": "http.disconnect"}  # the app reads no further
            return msg

        async def send_with_headers(msg):
            if state["too_large"]:
                return  # the 413 has been sent instead
            if msg["type"] == "http.response.start":
                state["started"] = True
                h = MutableHeaders(scope=msg)
                for k, v in self.headers.items():
                    h[k] = v
                if "cache-control" not in h:
                    h["cache-control"] = "no-store"
            await send(msg)

        try:
            await self.app(scope, limited_receive, send_with_headers)
        except Exception:
            if not state["too_large"]:
                raise  # only the cut-off read's own error is expected here


async def _too_large(send) -> None:
    await send({"type": "http.response.start", "status": 413,
                "headers": [(b"content-type", b"text/plain; charset=utf-8")]})
    await send({"type": "http.response.body", "body": b"Request too large"})
