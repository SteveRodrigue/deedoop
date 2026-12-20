"""The web UI answers from the first second, even while the database is being
upgraded.

After an update or a stop in the middle of a scan, opening the database can take
minutes on a big index (a large write-ahead log to fold in, new indexes to build). Until then the server used
not to listen at all, and deedoop looked dead. :class:`StartupGate` listens at
once: it serves a page that says what is happening and reloads itself, and
hands every request to the real app once it is ready. It shows no data and
takes no input, so it needs no sign-in (SC1, SC8).
"""

from __future__ import annotations

import collections
import html
import logging
import sqlite3
import threading
import time
from collections.abc import Callable

from .. import db, indexpace
from ..buildinfo import build_label
from ..control import fmt_bytes, fmt_seconds

log = logging.getLogger("deedoop.startup")

WAITING_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="refresh" content="{refresh}"><title>Starting · deedoop</title>
<style>
:root { color-scheme: light dark; --bg: #f3f5f8; --card: #fff; --ink: #14213d; --muted: #52607a; --line: #d5dbe4; }
@media (prefers-color-scheme: dark) { :root { --bg: #0e1622; --card: #162030; --ink: #e6edf5; --muted: #9aa8bc; --line: #26344a; } }
body { margin: 0; background: var(--bg); color: var(--ink); font: 16px/1.5 system-ui, sans-serif; }
main { max-width: 560px; margin: 12vh auto 0; padding: 0 16px; }
section { background: var(--card); border: 1px solid var(--line); border-radius: 12px; padding: 20px 24px; }
h1 { font-size: 20px; margin: 0 0 8px; } p { margin: 8px 0; } .muted { color: var(--muted); font-size: 14px; }
progress { width: 100%; height: 12px; accent-color: #0f766e; }
.warn { border-left: 4px solid #b45309; padding: 4px 0 4px 12px; }
.build { margin-top: 12px; text-align: center; }
h2 { font-size: 15px; margin: 16px 0 4px; }
pre.log { margin: 0; padding: 8px 10px; background: var(--bg); border: 1px solid var(--line); border-radius: 8px;
  font: 12px/1.45 ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; white-space: pre-wrap;
  overflow-wrap: anywhere; color: var(--muted); }
</style></head>
<body><main><section>
<h1>{title}</h1>
{body}
</section>
<p class="muted build">deedoop {build}</p>
</main></body></html>
"""

WAITING_TITLE = "deedoop is getting its database ready"
WAITING_BODY = """<p>After an update, or when the container stopped in the middle of a scan, opening a big index
can take several minutes, longer if the appdata folder is on an array disk rather than a pool.</p>
{now}
<p class="muted">This page reloads by itself every 5 seconds. Please leave the container running: a restart
redoes the step it was on, except the biggest ones, which carry on where they stopped. The container log
(Docker tab, deedoop icon, Logs) has every line.</p>"""
FAILED_TITLE = "deedoop could not open its database"
FAILED_BODY = """<p><strong>{problem}</strong></p>
<p>The container log (Docker tab, deedoop icon, Logs) has the details. Restart the container once the cause is
fixed; this page checks again every 30 seconds.</p>"""


def problem_text(e: BaseException) -> str:
    """What went wrong, in words fit for a page anyone can load: never the raw
    message, which may hold paths (SC8)."""
    msg = str(e).lower()
    if isinstance(e, sqlite3.DatabaseError) and ("malformed" in msg or "not a database" in msg):
        return ("The index file (deedoop.db in /config) is damaged. Move it and its -wal and -shm files aside; "
                "deedoop then starts with an empty index and the next scan rebuilds it.")
    if isinstance(e, sqlite3.OperationalError) and ("locked" in msg or "busy" in msg):
        return ("Another program is holding the index file (deedoop.db in /config). Make sure only one deedoop "
                "container uses this appdata folder.")
    if isinstance(e, sqlite3.OperationalError) and ("readonly" in msg or "unable to open" in msg or "disk i/o" in msg):
        return "The index file in /config cannot be read or written. Check the folder's permissions and free space."
    if isinstance(e, OSError):
        return "A file in /config cannot be read or written. Check the folder's permissions and free space."
    return f"Unexpected error ({type(e).__name__})."


HEADERS = [
    (b"content-type", b"text/html; charset=utf-8"),
    (b"cache-control", b"no-store"),
    (b"retry-after", b"5"),
    (b"content-security-policy", b"default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'"),
    (b"x-content-type-options", b"nosniff"),
    (b"referrer-policy", b"no-referrer"),
]


class _LastStep(logging.Handler):
    """Keeps the last messages of the database upgrade, to show on the page
    (Steve, 2026-12-16: "when it takes a long time, the user doesn't have any
    clue on what is going on"). Only ``deedoop.db``, ``deedoop.indexpace`` and
    ``deedoop.startup``, the upgrade's own words: never the setup code (SC8).
    At most ``LINES`` lines of ``LINE_CHARS`` characters each."""

    SOURCES = ("deedoop.db", "deedoop.indexpace", "deedoop.startup")
    LINES = 8
    LINE_CHARS = 240

    def __init__(self) -> None:
        super().__init__(logging.INFO)
        self.step = "opening the database"
        self.lines: collections.deque[tuple[float, str]] = collections.deque(maxlen=self.LINES)

    def emit(self, record: logging.LogRecord) -> None:
        if record.name in self.SOURCES:
            msg = record.getMessage()[: self.LINE_CHARS]
            self.step = msg
            self.lines.append((record.created, msg))


class StartupGate:
    """An ASGI app that serves :data:`WAITING_PAGE` until ``prepare()`` (run in
    a thread) returns the real app, then passes every request to it.
    ``prepare`` also starts the worker, so a scan carries on without waiting
    for a visit; ``shutdown`` stops it when the server stops."""

    def __init__(self, prepare: Callable[[], object], shutdown: Callable[[], None] | None = None):
        self._prepare = prepare
        self._shutdown = shutdown
        self.app = None
        self.error: BaseException | None = None
        self.ready = threading.Event()
        self._lock = threading.Lock()
        self._shutting_down = False
        self._shutdown_ran = False
        self._step = _LastStep()
        logging.getLogger("deedoop").addHandler(self._step)

    def _finish_shutdown(self, app) -> None:
        with self._lock:
            if self._shutdown_ran:
                return
            self._shutdown_ran = True
        if self._shutdown is not None:
            self._shutdown()
        if app is not None:
            state = getattr(app, "state", None)
            close_pool = getattr(state, "close_pool", None)
            if close_pool is not None:
                close_pool()
            elif (pool := getattr(state, "pool", None)) is not None:
                pool.close()

    def _run(self) -> None:
        app = None
        try:
            app = self._prepare()
        except BaseException as e:  # noqa: BLE001 - shown in the log and on the page's status
            self.error = e
            log.exception("deedoop could not open its database")
        finally:
            logging.getLogger("deedoop").removeHandler(self._step)
            with self._lock:
                shutting_down = self._shutting_down
                if not shutting_down:
                    self.app = app
            self.ready.set()
        if shutting_down and app is not None:
            self._finish_shutdown(app)

    def start(self) -> None:
        threading.Thread(target=self._run, name="deedoop-startup", daemon=True).start()

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] == "lifespan":
            await self._lifespan(receive, send)
            return
        if self.app is not None:
            await self.app(scope, receive, send)
            return
        if scope["type"] != "http":
            return
        is_head = scope.get("method") == "HEAD"
        path = scope.get("path", "")
        if path == "/healthz":  # up and working on it: Docker should not call it unhealthy
            body = b"" if is_head else (b"failed" if self.error else b"starting")
            status = 500 if self.error else 200
            await send({"type": "http.response.start", "status": status,
                        "headers": [(b"content-type", b"text/plain")]})
            await send({"type": "http.response.body", "body": body})
            return
        await send({"type": "http.response.start", "status": 503, "headers": HEADERS})
        await send({"type": "http.response.body", "body": b"" if is_head else self.page().encode()})

    def page(self) -> str:
        if self.error is not None:
            title, body, refresh = FAILED_TITLE, FAILED_BODY.replace("{problem}", html.escape(problem_text(self.error))), "30"
        else:
            title, body, refresh = WAITING_TITLE, WAITING_BODY.replace("{now}", self._now()), "5"
        return (WAITING_PAGE.replace("{title}", title).replace("{body}", body).replace("{refresh}", refresh)
                .replace("{build}", html.escape(build_label())))

    def _now(self) -> str:
        """The upgrade step with its progress, the part of it running now, what
        it has read and written, and the last lines it logged. All from memory:
        nothing is read from the index to draw it."""
        p = db.PROGRESS
        if not p.active:
            return f"<p><strong>Now: {html.escape(self._step.step)}</strong></p>" + self._log()
        out = [f"<p><strong>Step {p.step} of {p.steps}: {html.escape(p.label)}</strong></p>"]
        now = time.monotonic()
        if p.detail:
            since = f" (for {fmt_seconds(now - p.detail_started)})" if p.detail_started else ""
            out.append(f"<p>{html.escape(p.detail + since)}</p>")
        pct = p.percent()
        if pct is not None:
            line = f"{pct:.0f}% ({p.done:,} of {p.total:,}{' ' + p.unit if p.unit else ''})"
            left = eta(now - p.started, pct)
            if left:
                line += f" · {left}"
            out.append(f'<progress max="100" value="{pct:.1f}">{pct:.0f}%</progress>\n<p>{html.escape(line)}</p>')
        act = self._activity()
        if act:
            out.append(f'<p class="muted">{html.escape(act)}</p>')
        if p.warning:
            out.append(f'<p class="warn">{html.escape(p.warning)}</p>')
        return "\n".join(out) + self._log()

    @staticmethod
    def _activity() -> str:
        a = indexpace.activity()
        if not a["read"] and not a["written"] and not a["calm_wait"]:
            return ""
        bits = [f"So far the upgrade has read {fmt_bytes(a['read'])} and written {fmt_bytes(a['written'])}"]
        if a["rate"] is not None:
            bits[0] += f" ({fmt_bytes(int(a['rate']))}/s over the last minute)"
        text = bits[0] + "."
        if a["slept"] >= 1:
            text += f" It has paused {fmt_seconds(a['slept'])} in all to stay gentle on the server."
        if a["calm_wait"]:
            text += (f" Now waiting for the server to calm down ({a['calm_wait']['why']}), "
                     f"for {fmt_seconds(a['calm_wait']['seconds'])}.")
        return text

    def _log(self) -> str:
        lines = list(self._step.lines)
        if not lines:
            return ""
        text = "\n".join(f"{time.strftime('%H:%M', time.localtime(t))}  {m}" for t, m in lines)
        return f'<h2>Latest from the log</h2>\n<pre class="log">{html.escape(text)}</pre>'


    async def _lifespan(self, receive, send) -> None:
        while True:
            msg = await receive()
            if msg["type"] == "lifespan.startup":
                self.start()
                await send({"type": "lifespan.startup.complete"})
            elif msg["type"] == "lifespan.shutdown":
                with self._lock:
                    self._shutting_down = True
                    app = self.app
                if app is not None:
                    self._finish_shutdown(app)
                await send({"type": "lifespan.shutdown.complete"})
                return


def eta(elapsed: float, pct: float) -> str:
    """"about 1 h 20 min left" from the time so far (elapsed x (100 - X) / X,
    like a scan's phases), once there is enough to go on."""
    if pct < 1 or pct >= 100 or elapsed < 10:
        return ""
    left = elapsed * (100 - pct) / pct
    if left < 60:
        return "less than a minute left"
    mins = round(left / 60)
    if mins < 60:
        return f"about {mins}\u00a0min left"
    return f"about {mins // 60}\u00a0h {mins % 60:02d}\u00a0min left"
