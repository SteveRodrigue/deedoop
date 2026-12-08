"""FastAPI web UI. Server-rendered Jinja pages with htmx for live updates.

The UI never reads or writes the user's files. It reads the index, queues
jobs for the worker and changes settings.
"""

from __future__ import annotations

import datetime as dt
import errno
import io
import json
import logging
import os
import stat as stat_mod
import threading
import warnings
import zipfile
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any

import anyio
import anyio.to_thread
from fastapi import Depends, FastAPI, Form, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.concurrency import run_in_threadpool

from .. import (
    __version__,
    applog,
    auth,
    av,
    benchmark,
    changes,
    config,
    db,
    heartbeat,
    media_similar,
    pace,
    plans,
    queries,
    ramindex,
    resources,
    restarts,
    review_sort,
    scanners,
    similar,
    totals,
)
from .. import summaries as summaries_mod
from ..archive_index import LEVELS, level_of, refresh_coverage
from ..archives import read_member_bytes
from ..buildinfo import REPO_URL, build_info, build_label
from ..categories import CATEGORIES
from ..config import AppConfig
from ..config import load as load_config
from ..control import PHASE_NAMES, fmt_seconds, progress_view
from ..control import fmt_bytes as human_bytes
from ..discovery import RootError, add_custom_root, list_disks, list_shares, remove_root, sync_share_roots
from ..engine import slots as engine_slots
from ..imaging import THUMB_EXTS, NotAnImage, make_thumbnail
from ..metadata import exiftool_available
from ..tls import RENEW_DAYS, TlsInfo
from ..worker import JOB_NAMES as worker_job_names
from ..worker import Worker
from . import security
from .security import safe_next

HERE = Path(__file__).parent
LOG_PAGE_LINES = 2000  # lines of a job's log on the /log page: its start and its latest
APP_LOG = -1           # the Log page's "deedoop itself" entry (applog.py)

# Typed, bounded query and form values (SC7).
Page = Annotated[int, Query(ge=1, le=1_000_000)]
MinMb = Annotated[float, Query(ge=0, le=1e9)]
Short = Annotated[str, Query(max_length=300)]  # SC7: names, filters


@dataclass
class BrowseQuery:
    loc: str = ""
    dir: str = ""
    q: str = ""
    kind: str = ""
    year: str = ""
    camera: str = ""
    no_gps: str = ""
    no_date: str = ""
    dups: str = ""
    view: str = "list"
    artist: str = ""
    album: str = ""
    codec: str = ""
    length: str = ""


def browse_query(loc: Short = "", dir: Annotated[str, Query(max_length=4096)] = "", q: Short = "",
                 kind: Short = "", year: Short = "", camera: Short = "", no_gps: Short = "", no_date: Short = "",
                 dups: Short = "", view: Short = "list", artist: Short = "", album: Short = "",
                 codec: Annotated[str, Query(max_length=40)] = "",
                 length: Annotated[str, Query(max_length=10)] = "") -> BrowseQuery:
    return BrowseQuery(loc, dir, q, kind, year, camera, no_gps, no_date, dups,
                       view if view in ("list", "grid", "music") else "list", artist, album, codec, length)


AfterDir = Annotated[str, Query(max_length=4096)]
AfterName = Annotated[str, Query(max_length=1024)]
AfterRoot = Annotated[int, Query(ge=0, le=2**62)]
Skip = Annotated[int, Query(ge=0, le=10_000_000)]


PREVIEW_MARKS = 5_000
"""Up to this many marks, the Changes page checks which ones a removal would skip."""


def fmt_count(n) -> str:
    """1,234, or "–" for a count not saved yet (totals.py: the next job saves it)."""
    return f"{n:,}" if isinstance(n, int) else "–"


def fmt_time(ts: float | None) -> str:
    if not ts:
        return "never"
    return dt.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")


def tail_path(path: str | None, keep: int = 2) -> str:
    """'…/folder/file.ext' for a long path: the end is the part that changes
    while a scan runs, so cutting it off made the progress look stuck."""
    parts = (path or "").rstrip("/").split("/")
    return (path or "") if len(parts) <= keep + 2 else "…/" + "/".join(parts[-keep:])


def fmt_duration(seconds: float) -> str:
    s = int(seconds)
    h, rem = divmod(s, 3600)
    m, s = divmod(rem, 60)
    return f"{h}h {m:02d}m" if h else f"{m}m {s:02d}s"


def _lines(text: str) -> list[str]:
    return [line.strip() for line in text.splitlines() if line.strip()]



# POSTs that change who is signed in, never what the pages count.
ACCOUNT_POSTS = frozenset({"/login", "/first-run", "/logout", "/account/password", "/account/username",
                           "/account/signout-all"})


class ChangeCounter:
    """Calls ``on_change`` after every POST (pure ASGI, no database): the web UI's
    changes (marks, Review decisions, settings) outdate the page summaries.

    Signing in is not a change: when a phone signed in during a scan, every
    count was worked out again from a disk the scan kept busy, and the pages
    of both browsers waited behind those reads."""

    def __init__(self, app, on_change):
        self.app, self.on_change = app, on_change

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope.get("method") != "POST" or scope.get("path") in ACCOUNT_POSTS:
            return await self.app(scope, receive, send)
        # Before: the page after the redirect can never see the old numbers as
        # fresh. After: a count that started during the change is outdated too.
        self.on_change()
        try:
            await self.app(scope, receive, send)
        finally:
            self.on_change()


def create_app(cfg: AppConfig | None = None, worker: Worker | None = None, start_worker: bool = True,
               tls_info: TlsInfo | None = None) -> FastAPI:
    cfg = cfg or load_config()
    applog.install()  # the "deedoop itself" log, from the database upgrade on
    where = ramindex.prepare(cfg)  # the index kept in RAM: the newest copy first (ramindex.py)
    if where != "off":
        logging.getLogger("deedoop.ramindex").warning("Index in RAM at %s: %s", cfg.db_path, where)
    db.init(cfg.db_path)
    # Thumbnails of photos with damaged EXIF made Pillow print warnings with no file
    # name into the container log; scans record them, with the path, in the scan log.
    warnings.filterwarnings("ignore", category=UserWarning, module=r"PIL\.")
    worker = worker or Worker(cfg, isolate=True)  # jobs in their own process: pages stay quick

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if start_worker:
            worker.start()
        yield
        if start_worker:
            worker.shutdown()
        pool.close()

    # Pages reuse their database connections (db.Pool): opening one per request
    # waited on the disk again and again while a scan kept it busy.
    pool = db.Pool(cfg.db_path)
    network = security.Network(cfg.trusted_proxies)
    # Which media tools work is asked once, now, in the background: the first
    # page after a start ran ffmpeg itself, slow while a scan keeps the disk busy.
    threading.Thread(target=av.chromaprint_available, name="probe-tools", daemon=True).start()
    setup_code = auth.SetupCode()
    c0 = db.connect(cfg.db_path)
    try:
        auth.bootstrap(c0, cfg.admin_password, setup_code)
    finally:
        c0.close()

    # Every route runs the guard first: sign-in, CSRF, origin and host checks (SC1).
    app = FastAPI(title="deedoop", version=__version__, lifespan=lifespan, docs_url=None, redoc_url=None,
                  openapi_url=None, dependencies=[Depends(security.Guard(pool.get, network, worker.make_way))])
    app.state.cfg = cfg
    app.state.worker = worker
    app.state.pool = pool
    app.state.setup_code = setup_code
    app.add_middleware(security.SecurityHeaders, csp=security.content_security_policy(
        security.inline_script_hashes(HERE / "templates" / "base.html")))
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")

    # Heavy totals and checks show at once and refresh in the background
    # (summaries.py). Any POST can change what they count.
    sums = summaries_mod.Summaries(cfg.db_path, running_rev=lambda: worker.status.value("groups_built"))
    app.state.summaries = sums
    app.add_middleware(ChangeCounter, on_change=sums.changed)

    # The header's resource monitor reads /proc and the cgroup, never the index.
    app.state.monitor = resources.Monitor()

    def jobbar_view() -> tuple[dict | None, list[dict]]:
        """The running job for the status bar at the bottom of every page: what,
        which phase, how far, how fast; and any restart notice (restarts.py). No
        file names or paths, so it can show to signed-out visitors of the
        read-only view too (SC8)."""
        c = conn()
        try:
            active = db.active_job(c)
            queued_scan = c.execute("SELECT id FROM jobs WHERE type = 'scan' AND state = 'queued' "
                                    "ORDER BY id LIMIT 1").fetchone()
            notices = restarts.open_notices(c)
        finally:
            c.close()
        return _jobbar(active, queued_scan), notices

    def _jobbar(active, queued_scan) -> dict | None:
        if active is None:
            return None
        live = worker.status.snapshot() if worker.current_job == active["id"] else {}
        pv = progress_view(live, dt.datetime.now().timestamp()) if live else {}
        return {"id": active["id"], "type": active["type"], "name": worker_job_names.get(active["type"], "Job"),
                "running": bool(live), "paused": bool(live.get("paused_since")), "pv": pv,
                "queued_scan": queued_scan["id"] if queued_scan and queued_scan["id"] != active["id"] else None}

    def auth_context(request: Request) -> dict:
        sess = getattr(request.state, "session", None)
        jobbar, notices = jobbar_view()
        return {"session": sess, "signed_in": sess is not None, "jobbar": jobbar, "restart_notices": notices,
                "parity": worker.parity_view(),
                "needs_confirm": sess is not None and not sess.recently_confirmed(),
                "legacy_password": cfg.legacy_password_set, "sysload": request.app.state.monitor.recent(),
                "public_view": getattr(request.state, "public_view", False)}

    templates = Jinja2Templates(directory=HERE / "templates", context_processors=[auth_context])
    templates.env.filters["bytes"] = human_bytes
    templates.env.filters["num"] = fmt_count
    templates.env.filters["time"] = fmt_time
    templates.env.filters["tail"] = tail_path
    templates.env.filters["change_text"] = lambda ch: f"{ch[0]}: {ch[1]} → {ch[2]}"
    templates.env.globals["version"] = __version__
    templates.env.globals["build"] = build_info()
    templates.env.globals["repo_url"] = REPO_URL
    templates.env.globals["phase_names"] = PHASE_NAMES
    templates.env.globals["job_names"] = worker_job_names
    templates.env.globals["lengths"] = queries.LENGTHS
    templates.env.filters["seconds"] = fmt_seconds
    templates.env.filters["clock"] = lambda ts: dt.datetime.fromtimestamp(ts).strftime("%H:%M:%S") if ts else ""

    def conn():
        return pool.get()

    # -- heavy parts of pages, worked out in the background (summaries.py) ----------

    # -- saved totals that Review decisions keep up to date (totals.py) ---------------

    def review_totals(c, t: int) -> dict:
        v = totals.read(c, "review").value or {}
        return v if v.get("t") == t else {"media": v.get("media"), "removals": {}}

    def reviewed_removals(c) -> int | None:
        """Copies you chose not to keep in Review, for the matching that is on."""
        s = db.get_settings(c)
        t = threshold_of(s)
        v = totals.read(c, "review").value
        if not v:
            return None
        rm = v.get("removals") or {}
        n = int(rm.get("media_similar") or 0) if "media_similar" in scanners.methods(s) else 0
        if s.get("similar_matching"):
            if v.get("t") != t:
                return None
            n += int(rm.get("similar") or 0)
        return n

    def live_stats(c, snap: totals.Total | None = None) -> tuple[totals.Total, dict]:
        """The dashboard numbers with the index sizes, which are cheap and always current."""
        snap = snap or totals.read(c, "dashboard")
        stats = dict((snap.value or {}).get("stats") or {})
        size = 0
        for suffix in ("", "-wal", "-shm"):
            try:
                size += Path(str(cfg.db_path) + suffix).stat().st_size
            except OSError:
                pass
        stats.update(index_bytes=size, appdata_bytes=queries.appdata_bytes(cfg.config_dir))
        return snap, stats

    def render(request: Request, name: str, heavy: tuple[list, list[str]] = ((), ()), **ctx) -> HTMLResponse:
        """``heavy``: the summaries this page shows and the ids of the regions that
        show them, refetched with htmx until every one is fresh (base.html)."""
        ctx["heavy"] = summaries_mod.view(list(heavy[0]), list(heavy[1]))
        if "gate" not in ctx:
            c = conn()
            try:
                ctx["gate"] = changes.gate(c, cfg.mnt)
            finally:
                c.close()
        return templates.TemplateResponse(request, name, {"nav": name.split(".")[0], **ctx})

    def job_view(c) -> dict:
        active = db.active_job(c)
        last = c.execute(
            "SELECT * FROM jobs WHERE state NOT IN ('queued', 'running') AND type = 'scan' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        live = worker.status.snapshot() if worker.current_job else {}
        queued_scan = c.execute("SELECT id FROM jobs WHERE type = 'scan' AND state = 'queued' AND id != ? "
                                "ORDER BY id LIMIT 1", (active["id"] if active else 0,)).fetchone()
        now = dt.datetime.now().timestamp()
        elapsed = fmt_duration(now - live["started"]) if live.get("started") else ""
        last_progress = json.loads(last["progress"]) if last else {}
        last_walked = sum(d.get("walked", 0) for d in (last_progress.get("disks") or {}).values()) \
            if last and last["state"] == "done" else 0
        # Phase times of the last scan that finished (a stopped one only knows its first phases).
        done_scan = c.execute("SELECT progress FROM jobs WHERE type = 'scan' AND state = 'done' "
                              "ORDER BY id DESC LIMIT 1").fetchone()
        last_done = (json.loads(done_scan["progress"]) or {}) if done_scan else {}
        last_times = last_done.get("phase_times", {})
        return {
            "active": dict(active) if active else None,
            "last": dict(last) if last else None,
            "queued_scan": queued_scan["id"] if queued_scan else None,
            "last_progress": last_progress,
            "live": live,
            "elapsed": elapsed,
            "pv": progress_view(live, now, last_walked, last_times, last=last_done) if live else {},
            "last_took": fmt_duration(last_progress["active"]) if last_progress.get("active") else "",
            "log_tail": worker.status.recent_log(8) if worker.current_job else [],
            "paused": worker.control.paused if worker.current_job else False,
        }

    # -- sign-in (milestone 6.5) -------------------------------------------------------

    def _ip(request: Request) -> str:
        return getattr(request.state, "client_ip", "") or ""

    def _signed_in_redirect(request: Request, user_id: int, target: str) -> RedirectResponse:
        c = conn()
        try:
            token = auth.new_session(c, user_id, _ip(request), request.headers.get("user-agent", ""))
        finally:
            c.close()
        resp = RedirectResponse(safe_next(target), status_code=303)
        resp.set_cookie(auth.COOKIE, token, max_age=auth.SESSION_MAX, httponly=True, samesite="strict",
                        secure=network.is_https(request), path="/")
        return resp

    def public_status(c) -> dict:
        """What the sign-in page shows to anyone: no file names, no paths."""
        active = db.active_job(c)
        scan = c.execute("SELECT state FROM jobs WHERE type = 'scan' AND state IN ('queued', 'running') "
                         "ORDER BY id LIMIT 1").fetchone()
        last = c.execute("SELECT finished_at, state FROM jobs WHERE type = 'scan' AND state NOT IN ('queued', 'running') "
                         "ORDER BY id DESC LIMIT 1").fetchone()
        # The last dashboard numbers, however old: this page must never wait for a count.
        st = (totals.read(c, "dashboard").value or {}).get("stats", {})
        return {"scanning": scan is not None and scan["state"] == "running",
                "scan_queued": scan is not None and scan["state"] == "queued", "busy": active is not None,
                "last_scan": last["finished_at"] if last else None, "last_state": last["state"] if last else "",
                "files": st.get("files", 0), "groups": st.get("groups", 0), "wasted": st.get("total_wasted", 0)}

    def _login_page(request: Request, c, *, next: str = "/", error: str = "", ticket: str = ""):
        first_run = not auth.has_admin(c)
        if first_run and not ticket:
            setup_code.current()  # makes sure a valid code is in the log
        return templates.TemplateResponse(request, "login.html", {
            "nav": "login", "next": safe_next(next), "error": error, "first_run": first_run,
            "ticket": ticket, "status": public_status(c), "public_view": request.state.public_view,
            "gate": {"open": False}})

    @app.get("/login", response_class=HTMLResponse)
    def login_page(request: Request, next: str = "/", error: str = ""):
        if request.state.session is not None:
            return RedirectResponse(safe_next(next), status_code=303)
        c = conn()
        try:
            return _login_page(request, c, next=next, error=error)
        finally:
            c.close()

    @app.post("/login")
    def login(request: Request, username: Annotated[str, Form(max_length=64)] = "",
              password: Annotated[str, Form(max_length=auth.MAX_PASSWORD)] = "", next: str = Form("/")):
        c = conn()
        try:
            try:
                uid = auth.authenticate(c, username, password, _ip(request))
            except auth.AuthError as e:
                return RedirectResponse(f"/login?next={_q(safe_next(next))}&error={_q(str(e))}", status_code=303)
            auth.event(c, "signin", username.strip(), _ip(request))
        finally:
            c.close()
        return _signed_in_redirect(request, uid, next)

    @app.post("/first-run")
    def first_run(request: Request, code: Annotated[str, Form(max_length=64)] = "",
                  ticket: Annotated[str, Form(max_length=128)] = "",
                  username: Annotated[str, Form(max_length=64)] = "admin",
                  password: Annotated[str, Form(max_length=auth.MAX_PASSWORD)] = "",
                  password2: Annotated[str, Form(max_length=auth.MAX_PASSWORD)] = ""):
        """Two steps. 1: the setup code from the log; a right one returns the
        account form with a ticket. 2: the ticket, user name and password."""
        c = conn()
        try:
            if auth.has_admin(c):
                return RedirectResponse("/login", status_code=303)
            # Wrong codes and tickets are throttled like wrong passwords.
            wait = auth.lockout_remaining(c, _ip(request))
            if wait:
                return RedirectResponse(f"/login?error={_q('Too many wrong setup codes. Try again later.')}",
                                        status_code=303)
            if not ticket:
                if not setup_code.check(code):
                    try:
                        auth.authenticate(c, "(setup code)", "", _ip(request))
                    except auth.AuthError:
                        pass
                    return RedirectResponse(f"/login?error={_q('That setup code is wrong or has expired. The current code is in the container log.')}",
                                            status_code=303)
                return _login_page(request, c, ticket=setup_code.issue_ticket())
            if not setup_code.check_ticket(ticket):
                try:
                    auth.authenticate(c, "(setup code)", "", _ip(request))
                except auth.AuthError:
                    pass
                return RedirectResponse(f"/login?error={_q('That step took too long. Enter the setup code again.')}",
                                        status_code=303)
            if password != password2:
                return _login_page(request, c, ticket=ticket, error="The two passwords are different.")
            try:
                uid = auth.create_admin(c, username, password)
            except auth.AuthError as e:
                return _login_page(request, c, ticket=ticket, error=str(e))
            setup_code.burn()
            auth.event(c, "admin_created", username.strip(), _ip(request), "with the setup code")
        finally:
            c.close()
        return _signed_in_redirect(request, uid, "/setup")

    @app.post("/logout")
    def logout(request: Request):
        c = conn()
        try:
            auth.end_session(c, request.cookies.get(auth.COOKIE))
            auth.event(c, "signout", request.state.session.username, _ip(request))
        finally:
            c.close()
        resp = RedirectResponse("/login", status_code=303)
        resp.delete_cookie(auth.COOKIE, path="/")
        return resp

    def _confirm(request: Request, c, password: str) -> str | None:
        """Dangerous actions need the password if it was typed more than 10
        minutes ago. Return an error message, or None when confirmed."""
        sess = request.state.session
        if sess.recently_confirmed():
            return None
        if not password:
            return "Enter your password to confirm."
        try:
            auth.confirm_password(c, sess, password, _ip(request))
        except auth.AuthError as e:
            return str(e)
        return None

    @app.post("/account/password")
    def account_password(request: Request, current: Annotated[str, Form(max_length=auth.MAX_PASSWORD)] = "",
                         password: Annotated[str, Form(max_length=auth.MAX_PASSWORD)] = "",
                         password2: Annotated[str, Form(max_length=auth.MAX_PASSWORD)] = ""):
        sess = request.state.session
        c = conn()
        try:
            try:
                auth.authenticate(c, sess.username, current, _ip(request))
            except auth.AuthError as e:
                return RedirectResponse(f"/setup?error={_q('Current password: ' + str(e))}#account", status_code=303)
            if password != password2:
                return RedirectResponse(f"/setup?error={_q('The two new passwords are different.')}#account",
                                        status_code=303)
            try:
                auth.set_password(c, sess.user_id, password)  # also signs out every session
            except auth.AuthError as e:
                return RedirectResponse(f"/setup?error={_q(str(e))}#account", status_code=303)
            auth.event(c, "password_changed", sess.username, _ip(request))
        finally:
            c.close()
        return _signed_in_redirect(request, sess.user_id, "/setup?saved=password#account")

    @app.post("/account/username")
    def account_username(request: Request, username: Annotated[str, Form(max_length=64)] = ""):
        sess = request.state.session
        c = conn()
        try:
            try:
                auth.rename_admin(c, sess.user_id, username)
            except auth.AuthError as e:
                return RedirectResponse(f"/setup?error={_q(str(e))}#account", status_code=303)
            auth.event(c, "username_changed", username.strip(), _ip(request), f"was {sess.username}")
        finally:
            c.close()
        return RedirectResponse("/setup?saved=account#account", status_code=303)

    @app.post("/account/signout-all")
    def account_signout_all(request: Request):
        c = conn()
        try:
            n = auth.end_all_sessions(c)
            auth.event(c, "signout_all", request.state.session.username, _ip(request), f"{n} sessions ended")
        finally:
            c.close()
        resp = RedirectResponse("/login", status_code=303)
        resp.delete_cookie(auth.COOKIE, path="/")
        return resp

    @app.post("/setup/access")
    def setup_access(public_view: str = Form(""), allowed_hosts: Annotated[str, Form(max_length=4000)] = ""):
        hosts = [h.strip().lower() for h in _lines(allowed_hosts.replace(",", "\n"))]
        c = conn()
        try:
            db.set_settings(c, {"public_view": bool(public_view), "allowed_hosts": hosts})
        finally:
            c.close()
        return RedirectResponse("/setup?saved=access#access", status_code=303)

    def _who(request: Request, c, action_id: int) -> None:
        sess = request.state.session
        c.execute("UPDATE actions SET username = ?, ip = ? WHERE id = ?", (sess.username, _ip(request), action_id))

    # -- pages ----------------------------------------------------------------

    DASHBOARD_NOTICES = {
        "noshares": ("err", "There is nothing to scan yet: tick the shares to scan on the Setup screen and save, "
                            "then start the scan."),
        "queued": ("ok", "Scan queued: it starts as soon as the job that is running now finishes."),
    }

    @app.get("/guide/array", response_class=HTMLResponse)
    def guide_array(request: Request):
        """What an index on an array disk means, and what to change (read-only)."""
        c = conn()
        try:
            settings = db.get_settings(c)
            place = pace.index_place(cfg.config_dir, cfg.mnt)
            n_disks = len({r["disk"] for r in c.execute("SELECT disk FROM roots WHERE enabled = 1")}) or 1
            return render(request, "guide_array.html", place=place, settings=settings,
                          checks=pace.array_checklist(place, settings, cfg.thumbs_dir, cfg.config_dir,
                                                      engine_slots(settings, n_disks)), **job_view(c))
        finally:
            c.close()

    @app.get("/", response_class=HTMLResponse)
    def dashboard(request: Request, notice: Annotated[str, Query(max_length=16)] = ""):
        c = conn()
        try:
            snap, dsnap = totals.read(c, "dashboard"), totals.read(c, "disks")
            snap, stats = live_stats(c, snap)
            roots = c.execute("SELECT COUNT(*) FROM roots WHERE enabled = 1").fetchone()[0]
            benchmarked = c.execute("SELECT 1 FROM benchmarks LIMIT 1").fetchone() is not None
            return render(request, "dashboard.html", stats=stats, roots=roots, benchmarked=benchmarked,
                          numbers=snap, by_cat=(snap.value or {}).get("by_cat", []), disk_snap=dsnap,
                          disks=(dsnap.value or {}).get("disks", []),
                          settings=(s := db.get_settings(c)), methods_on=scanners.methods(s),
                          raw_only=scanners.raw_only(s), notice=DASHBOARD_NOTICES.get(notice),
                          index_on_array=pace.index_on_array(cfg.db_path.parent, cfg.mnt),
                          ram=worker.saver if worker.saver.enabled else None, **job_view(c))
        finally:
            c.close()

    @app.get("/partials/jobbar", response_class=HTMLResponse)
    def jobbar_partial(request: Request):
        return templates.TemplateResponse(request, "_jobbar.html", {})

    @app.get("/partials/resources", response_class=HTMLResponse)
    def resources_partial(request: Request):
        """The header's resource monitor, polled every few seconds by every open page.
        Rendered without the page context, whose job bar and notices read the
        index: this answer comes from /proc and the cgroup only, so it stays quick
        while a scan holds the database."""
        html = templates.env.get_template("_resources_oob.html").render(r=request.app.state.monitor.reading())
        return HTMLResponse(html)

    @app.get("/partials/status", response_class=HTMLResponse)
    def status_partial(request: Request):
        c = conn()
        try:
            return templates.TemplateResponse(request, "_status.html", {**job_view(c), "settings": db.get_settings(c)})
        finally:
            c.close()

    @app.get("/setup", response_class=HTMLResponse)
    def setup(request: Request, error: str = "", saved: str = ""):
        c = conn()
        try:
            disks = list_disks(cfg.mnt)
            shares = list_shares(cfg.mnt, disks)
            settings = db.get_settings(c)
            roots = c.execute("SELECT * FROM roots ORDER BY source, path").fetchall()
            bench_row = c.execute("SELECT * FROM benchmarks ORDER BY id DESC LIMIT 1").fetchone()
            bench = json.loads(bench_row["result"]) if bench_row else None
            applied = settings["bench_applied"]
            dsnap = totals.read(c, "disks")
            counted = dsnap.value or {}
            disk_files = {r["disk"]: r["files"] for r in counted.get("disks", [])}
            gate = changes.gate(c, cfg.mnt)
            # Per share, the disk paths that hold it: what to add as writable folders.
            share_paths: dict[str, list[dict]] = {}
            for r in roots:
                if r["share"] and r["enabled"]:
                    share_paths.setdefault(r["share"], []).append(
                        {"path": r["path"], "disk": r["disk"], "writable": gate["where"].writable(r["path"])})
            bench_for = benchmark.for_pace(bench["proposal"], settings) if bench else None
            return render(request, "setup.html", disks=disks, shares=shares, settings=settings, counted=dsnap.ready,
                          share_paths=share_paths,
                          roots=roots, root_counts={k: v for k, v in counted.get("roots", [])}, disk_files=disk_files,
                          totals_at=dsnap,
                          bench=bench, bench_for=bench_for,
                          bench_rows=benchmark.compare(settings, bench_for) if bench_for else [],
                          bench_applied=applied if applied and bench_row and applied.get("bench_id") == bench_row["id"]
                          else None, error=error, saved=saved,
                          mnt=str(cfg.mnt), exiftool=exiftool_available(), gate=gate, umask=f"{config.umask():03o}",
                          folder_mode=f"{config.folder_mode():o}",
                          scanner_rows=scanners.status(settings), raw_only=scanners.raw_only(settings),
                          takeout_found=counted.get("takeout"),  # saved by the last scan (totals.py), never counted here
                          chromaprint=av.tools_available() and av.chromaprint_available(),
                          tls=tls_info or TlsInfo(), request_https=network.is_https(request),
                          renew_days=RENEW_DAYS, index_notes=pace.index_notes(cfg.config_dir, cfg.mnt),
                          cpu_note=pace.cpu_share_note(),
                          events=auth.recent_events(c) if request.state.session else [], **job_view(c))
        finally:
            c.close()

    @app.post("/setup/shares")
    async def setup_shares(request: Request):
        form = await request.form()
        selected = sorted(set(form.getlist("share")))

        def save() -> None:  # in a thread: SQLite may wait for a scan, and the event loop must not
            c = conn()
            try:
                db.set_settings(c, {"shares": selected})
                sync_share_roots(c, cfg.mnt)
            finally:
                c.close()

        await run_in_threadpool(save)
        return RedirectResponse("/setup?saved=shares", status_code=303)

    @app.post("/setup/custom")
    def setup_custom(path: str = Form(...)):
        c = conn()
        try:
            add_custom_root(c, cfg.mnt, path)
        except RootError as e:
            return RedirectResponse(f"/setup?error={_q(str(e))}", status_code=303)
        finally:
            c.close()
        return RedirectResponse("/setup?saved=folder", status_code=303)

    @app.post("/setup/root/{root_id}/remove")
    def setup_remove_root(root_id: int):
        c = conn()
        try:
            row = c.execute("SELECT * FROM roots WHERE id = ?", (root_id,)).fetchone()
            if row and row["source"] == "share":
                s = db.get_settings(c)
                db.set_settings(c, {"shares": [x for x in s["shares"] if x != row["share"]]})
            remove_root(c, root_id)
        finally:
            c.close()
        return RedirectResponse("/setup?saved=removed", status_code=303)

    @app.post("/setup/settings")
    def setup_settings(
        exclusions: str = Form(""),
        takeout_paths: str = Form(""),
        min_size: int = Form(1),
        disk_mode: str = Form("single"),
        parallel_disks: int = Form(2),
        hash_threads: int = Form(1),
        scan_pace: str = Form("gentle"),
        read_limit_mbps: int = Form(pace.DEFAULT_LIMIT_MBPS),
        gentle_limit: str = Form("busy"),
        busy_target_pct: int = Form(pace.DEFAULT_BUSY_PCT),
        step_aside: str = Form(""),
        schedule_enabled: str = Form(""),
        schedule_start: str = Form("01:00"),
        schedule_end: str = Form("07:00"),
        resume_after_restart: str = Form(""),
        log_detail: str = Form(""),
        pause_for_parity: str = Form(""),
        image_matching: str = Form(""),
        metadata: str = Form(""),
        archives_everywhere: str = Form(""),
        similar_matching: str = Form(""),
        similar_threshold: int = Form(similar.DEFAULT_THRESHOLD),
        similar_media: str = Form(""),
        scan_photo: str = Form(""),
        scan_video: str = Form(""),
        scan_audio: str = Form(""),
        scan_archive: str = Form(""),
        archive_scope: str = Form(""),
    ):
        if disk_mode not in ("single", "parallel"):
            return RedirectResponse("/setup?error=Unknown+disk+mode", status_code=303)
        if scan_pace not in pace.PACES:
            return RedirectResponse("/setup?error=Unknown+scan+speed", status_code=303)
        if gentle_limit not in pace.GENTLE_LIMITS:  # SC7: one of the known choices; the % is clamped below
            return RedirectResponse("/setup?error=Unknown+gentle+limit", status_code=303)
        if archive_scope not in ("", "off", "takeout", "every"):
            return RedirectResponse("/setup?error=Unknown+archive+choice", status_code=303)
        if log_detail not in ("", *heartbeat.LOG_DETAILS):  # SC7: one of the known choices
            return RedirectResponse("/setup?error=Unknown+log+detail", status_code=303)
        try:
            dt.datetime.strptime(schedule_start, "%H:%M")
            dt.datetime.strptime(schedule_end, "%H:%M")
        except ValueError:
            return RedirectResponse("/setup?error=Times+must+look+like+01:00", status_code=303)
        c = conn()
        try:
            before = db.get_settings(c)
            # The archive card's one choice is stored as the two settings it replaces, so
            # older settings and forms (scan_archive, archives_everywhere) still work.
            # Off keeps "every archive" as it was, for when the scanner comes back on.
            if archive_scope:
                scan_archive = "1" if archive_scope != "off" else ""
                everywhere = archive_scope == "every" if archive_scope != "off" else before["archives_everywhere"]
            else:
                everywhere = bool(archives_everywhere)
            toggles = {"photo": bool(scan_photo), "video": bool(scan_video), "audio": bool(scan_audio),
                       "archive": bool(scan_archive)}
            db.set_settings(c, {
                "scanners": toggles,
                "exclusions": _lines(exclusions),
                "takeout_paths": _lines(takeout_paths),
                "min_size": max(1, min_size),
                "disk_mode": disk_mode,
                "parallel_disks": max(2, min(parallel_disks, 32)),
                "hash_threads": max(1, min(hash_threads, 64)),
                "scan_pace": scan_pace,
                "read_limit_mbps": max(pace.MIN_LIMIT_MBPS, min(read_limit_mbps, pace.MAX_LIMIT_MBPS)),
                "gentle_limit": gentle_limit,
                "busy_target_pct": max(pace.MIN_BUSY_PCT, min(busy_target_pct, pace.MAX_BUSY_PCT)),
                "step_aside": bool(step_aside),
                "schedule_enabled": bool(schedule_enabled),
                "schedule_start": schedule_start,
                "schedule_end": schedule_end,
                "resume_after_restart": bool(resume_after_restart),
                "log_detail": log_detail or before.get("log_detail", heartbeat.DEFAULT_DETAIL),
                "pause_for_parity": bool(pause_for_parity),
                "image_matching": bool(image_matching),
                "metadata": bool(metadata),
                "archives_everywhere": everywhere,
                "similar_matching": bool(similar_matching),
                "similar_threshold": max(0, min(similar_threshold, similar.MAX_DISTANCE)),
                "similar_media": bool(similar_media),
            })
            after = db.get_settings(c)
            # A scanner or method turned off: drop its groups and marks now, without
            # waiting for the next scan. One turned on needs a scan to read files.
            regroup = (scanners.methods(before) != scanners.methods(after)
                       or scanners.active(before, "archive") != scanners.active(after, "archive"))
            if regroup and db.active_job(c) is None and c.execute("SELECT 1 FROM groups LIMIT 1").fetchone():
                db.enqueue_job(c, "regroup")
        finally:
            c.close()
        worker.wake()
        return RedirectResponse("/setup?saved=settings#scanners", status_code=303)

    @app.post("/setup/changes")
    def setup_changes(request: Request, allow_changes: str = Form(""), allow_direct_delete: str = Form(""),
                      quarantine_days: int = Form(30), paranoid_checks: str = Form(""),
                      password: Annotated[str, Form(max_length=auth.MAX_PASSWORD)] = ""):
        c = conn()
        try:
            before = db.get_settings(c)
            opening = (bool(allow_changes) and not before["allow_changes"]) or (
                bool(allow_changes) and bool(allow_direct_delete) and not before["allow_direct_delete"])
            if opening and (err := _confirm(request, c, password)):
                return RedirectResponse(f"/setup?error={_q(err)}#changes", status_code=303)
            db.set_settings(c, {"allow_changes": bool(allow_changes),
                                "allow_direct_delete": bool(allow_changes) and bool(allow_direct_delete),
                                "quarantine_days": max(0, min(quarantine_days, 3650)),
                                "paranoid_checks": bool(paranoid_checks)})
        finally:
            c.close()
        return RedirectResponse("/setup?saved=changes#changes", status_code=303)

    @app.post("/setup/recount")
    def setup_recount():
        """Work out the page totals again, as a job (totals.py): for when they look
        wrong, or files changed outside deedoop. Queued behind any running job."""
        c = conn()
        try:
            if c.execute("SELECT 1 FROM jobs WHERE type = 'recount' AND state IN ('queued', 'running')").fetchone():
                return RedirectResponse("/setup?saved=recount_queued#totals", status_code=303)
            db.enqueue_job(c, "recount")
        finally:
            c.close()
        worker.wake()
        return RedirectResponse("/setup?saved=recount_started#totals", status_code=303)

    @app.post("/setup/benchmark")
    def setup_benchmark():
        c = conn()
        try:
            if db.active_job(c) is not None:
                # It reads the same disks as a scan, so the numbers would be wrong.
                err = "The benchmark cannot run while a scan or another job is running. Run it when that finishes."
                return RedirectResponse(f"/setup?error={_q(err)}#benchmark", status_code=303)
            if worker.array.running:
                # A parity check reads every disk too: the benchmark would measure it (parity.py).
                err = (f"Unraid is running a {worker.array.op.label.lower()}, which reads every disk, so the "
                       "benchmark's numbers would be wrong. Run it when that ends.")
                return RedirectResponse(f"/setup?error={_q(err)}#benchmark", status_code=303)
            db.enqueue_job(c, "benchmark")
        finally:
            c.close()
        worker.wake()
        return RedirectResponse("/setup?saved=bench_started#benchmark", status_code=303)

    @app.post("/setup/benchmark/apply")
    def setup_benchmark_apply():
        c = conn()
        try:
            bench = c.execute("SELECT id, result FROM benchmarks ORDER BY id DESC LIMIT 1").fetchone()
            if not bench:
                return RedirectResponse(f"/setup?error={_q('Run the benchmark first.')}#benchmark", status_code=303)
            settings = db.get_settings(c)
            proposal = benchmark.for_pace(json.loads(bench["result"])["proposal"], settings)
            rows = benchmark.compare(settings, proposal)
            db.set_settings(c, {**benchmark.proposal_settings(proposal), "bench_applied": {
                "at": dt.datetime.now().timestamp(), "bench_id": bench["id"],
                "changes": [[r["label"], r["current"], r["proposed"]] for r in rows if r["changed"]]}})
        finally:
            c.close()
        return RedirectResponse("/setup?saved=benchmark#disk-mode", status_code=303)

    @app.post("/setup/benchmark/dismiss")
    def setup_benchmark_dismiss():
        c = conn()
        try:
            db.set_settings(c, {"bench_hint_dismissed": True})
        finally:
            c.close()
        return RedirectResponse("/", status_code=303)

    @app.get("/duplicates", response_class=HTMLResponse)
    def duplicates(request: Request, method: str = "exact", category: str = "", q: str = "", min_mb: MinMb = 0,
                   disk: str = "", group: int = 0, archives: str = "", page: Page = 1, msg: str = "", error: str = ""):
        method = method if method in queries.METHODS else "exact"
        flt = queries.GroupFilter(method=method, category=category, q=q, min_size=int(min_mb * 1e6), disk=disk,
                                  group=group, archives=bool(archives), page=page)
        c = conn()
        try:
            # The method counts are saved by the jobs that build the groups and
            # follow Review decisions (totals.py); the marked total reads only
            # the marks table, so it is counted now.
            msnap = totals.read(c, "method_counts")
            all_counts = msnap.value or {}
            # Unfiltered or by category, the totals are saved (totals.py): no need to
            # read every group again. Other filters count the biggest groups only
            # (queries.GROUP_COUNT_CAP): "1,000+ groups".
            known, capped = None, False
            if flt.unfiltered():
                known = all_counts.get(method)
            elif flt.category_only() and "by_category" in all_counts:
                known = (all_counts["by_category"].get(method) or {}).get(category) or [0, 0]
            if known is None:
                flt.match_once(c)
                n, w, capped = queries.count_groups(c, flt)
                known = [n, w]
            groups, total, wasted = queries.list_groups(c, flt, known=tuple(known))
            members = queries.group_members(c, [g["id"] for g in groups])
            disks = [r[0] for r in c.execute("SELECT DISTINCT disk FROM roots WHERE enabled = 1 ORDER BY disk")]
            pages = max(1, -(-total // flt.per_page))
            if capped:  # the next page is there as long as this one is full
                pages = max(pages, flt.page + (len(groups) == flt.per_page))
            qs = _q_params(method=method if method != "exact" else "", category=category, q=q,
                           min_mb=min_mb or "", disk=disk, group=group or "", archives=archives)
            settings = db.get_settings(c)
            shown = scanners.methods(settings)
            if method not in shown:
                shown.append(method)  # turned off: still reachable from a link, with a note
            counts = {m: all_counts.get(m) for m in shown}
            return render(request, "duplicates.html", groups=groups,
                          totals_at=msnap, members=members, total=total, capped=capped,
                          total_text=f"{total:,}+" if capped else f"{total:,}",
                          wasted=wasted, flt=flt, pages=pages, categories=CATEGORIES, disks=disks, qs=qs,
                          min_mb=min_mb or "", methods={m: queries.METHODS[m] for m in shown}, counts=counts,
                          method_on=method in scanners.methods(settings), media_fields=queries.MEDIA_FIELDS,
                          settings=settings, marked=changes.marked_in_groups(c, [g["id"] for g in groups]),
                          marks=changes.marks_summary(c), keeper_rules=changes.KEEPER_RULES, msg=msg, error=error,
                          back=str(request.url.path) + ("?" + str(request.url.query) if request.url.query else ""))
        finally:
            c.close()

    # Browse answers at once and fetches the rest as it is needed: the first
    # page of files comes with the page, the next ones a page at a time ("Show
    # more"), and a search's file count right after the page is shown (it can
    # read much of a big index). The filter lists are saved by jobs (totals.py).

    def browse_filter(c, bq: BrowseQuery) -> tuple[list[dict], str, queries.BrowseFilter]:
        locs = queries.locations(c)
        loc = bq.loc or (locs[0]["key"] if locs else "")
        flt = queries.BrowseFilter(loc=loc, dir=bq.dir.strip("/"), q=bq.q, kind=bq.kind, year=bq.year,
                                   camera=bq.camera, no_gps=bool(bq.no_gps), no_date=bool(bq.no_date),
                                   dups=bool(bq.dups), artist="" if bq.view == "music" else bq.artist,
                                   album=bq.album, codec=bq.codec, length=bq.length)
        return locs, loc, flt

    def browse_qs(bq: BrowseQuery, loc: str, flt: queries.BrowseFilter) -> tuple[str, str]:
        """The filters as a query string, and the whole query of this listing."""
        filters = _q_params(q=bq.q, kind=bq.kind, year=bq.year, camera=bq.camera, no_gps=bq.no_gps,
                            no_date=bq.no_date, dups=bq.dups, artist=flt.artist, album=bq.album, codec=bq.codec,
                            length=bq.length, view=bq.view if bq.view != "list" else "")
        return filters, _q_params(loc=loc, dir=flt.dir) + ("&" + filters if filters else "")

    def browse_cursor(after_dir: str, after_name: str, after_root: int, skip: int):
        return (after_dir, after_name, after_root) if after_root else None, skip

    @app.get("/browse", response_class=HTMLResponse)
    def browse(request: Request, bq: Annotated[BrowseQuery, Depends(browse_query)], after_dir: AfterDir = "",
               after_name: AfterName = "", after_root: AfterRoot = 0, skip: Skip = 0):
        c = conn()
        try:
            locs, loc, flt = browse_filter(c, bq)
            music_view = bq.view == "music"
            after, skip = browse_cursor(after_dir, after_name, after_root, skip)
            res = queries.browse(c, flt, after, skip) if not music_view else {
                "subdirs": [], "files": [], "next": None, "base": queries.loc_roots(c, loc)[1]}
            music = None
            if music_view:
                # A share's artists read every song: jobs save them (totals.py).
                saved = totals.read(c, "music")
                music = queries.music(c, queries.BrowseFilter(loc=loc, dir=flt.dir, artist=bq.artist),
                                      saved.value if saved.ready else None)
            crumbs, acc = [], []
            for part in flt.dir.split("/") if flt.dir else []:
                acc.append(part)
                crumbs.append((part, "/".join(acc)))
            filters, listing = browse_qs(bq, loc, flt)
            # A folder's own count is one short range of the index; a search's comes later.
            count = queries.browse_count(c, flt) if not flt.flat and not music_view else None
            s = db.get_settings(c)
            # The filter lists read whole tables: jobs save them (totals.py), the page only reads them.
            facets = totals.read(c, "facets")
            return render(request, "browse.html", locs=locs, flt=flt, res=res, crumbs=crumbs,
                          categories=CATEGORIES, view=bq.view, filters=filters, listing=listing, loc=loc,
                          music=music, artist=bq.artist, count=count, continued=bool(after or skip),
                          facets=facets.value if facets.ready else None,
                          media_on=bool(scanners.media_kinds(s)), audio_on=scanners.active(s, "audio"))
        finally:
            c.close()

    @app.get("/browse/more", response_class=HTMLResponse)
    def browse_more(request: Request, bq: Annotated[BrowseQuery, Depends(browse_query)], after_dir: AfterDir = "",
                    after_name: AfterName = "", after_root: AfterRoot = 0, skip: Skip = 0):
        """The next page of files, added under the ones shown."""
        c = conn()
        try:
            _locs, loc, flt = browse_filter(c, bq)
            res = queries.browse(c, flt, *browse_cursor(after_dir, after_name, after_root, skip))
            _filters, listing = browse_qs(bq, loc, flt)
            return templates.TemplateResponse(request, "_browse_more.html", {
                "res": res, "flt": flt, "view": bq.view, "listing": listing})
        finally:
            c.close()

    @app.get("/browse/count", response_class=HTMLResponse)
    def browse_count(request: Request, bq: Annotated[BrowseQuery, Depends(browse_query)]):
        c = conn()
        try:
            _locs, loc, flt = browse_filter(c, bq)
            n, more = queries.browse_count(c, flt)
            _filters, listing = browse_qs(bq, loc, flt)
            return templates.TemplateResponse(request, "_browse_count.html", {
                "count": (n, more), "flt": flt, "listing": listing})
        finally:
            c.close()

    @app.get("/file/{file_id}", response_class=HTMLResponse)
    def file_page(request: Request, file_id: int):
        c = conn()
        try:
            f = queries.file_detail(c, file_id)
            if f is None:
                return Response("No such file in the index", status_code=404)
            s = db.get_settings(c)
            return render(request, "file.html", f=f,
                          similar=queries.similar_for_file(c, file_id, threshold_of(s)) if s["similar_matching"] else [])
        finally:
            c.close()

    # Thumbnails are made at most two at a time, and a request waits for its
    # turn without holding one of the threads that answer pages. A list of 100
    # photos asked for 100 thumbnails at once: 40 threads read the array disk
    # together, and the next folder you opened waited behind them (12 s on a
    # simulated array disk, which made all 100 in 11 s anyway). A thumbnail
    # whose page was left while it waited is not made at all.
    thumb_slots = anyio.CapacityLimiter(2)

    def thumb_row(file_id: int):
        c = conn()
        try:
            sql = (f"SELECT f.dir, f.name, f.ext, f.size, f.mtime_ns, r.path, {queries.CONTAINER_COLS} "  # noqa: S608
                   f"FROM files f JOIN roots r ON r.id = f.root_id {queries.CONTAINER_JOINS} WHERE f.id = ?")  # SC5: constants
            return c.execute(sql, (file_id,)).fetchone()
        finally:
            c.close()

    def cached_thumb(dest: Path) -> bool:
        if dest.exists():
            _used(dest)
            return True
        return False

    def make_thumb(file_id: int, r, dest: Path, size: int) -> Response | None:
        """Make the thumbnail at ``dest``; a response when there is none to make."""
        if dest.exists():  # another request made it while this one waited
            return None
        folder = dest.parent
        for old in folder.glob(f"{file_id}-*.jpg"):  # the file changed since
            old.unlink(missing_ok=True)
        try:
            if r["ext"] in av.VIDEO_EXTS:
                still = video_still(file_id)
                if still is None:
                    return Response(status_code=404)
                make_thumbnail(str(still), dest, size)
            elif r["container_id"]:
                archive = str(Path(r["path"]) / r["c1_dir"] / r["c1_name"])
                with _open_regular(archive):  # checked, as /media does (issue #89)
                    pass
                member = f"{r['dir']}/{r['name']}" if r["dir"] else r["name"]
                make_thumbnail(io.BytesIO(read_member_bytes(archive, member)), dest, size)
            else:
                # As /media: never through a symlink swapped in after the
                # scan, and only the file the scan saw (issue #89).
                with _open_regular(str(Path(r["path"]) / r["dir"] / r["name"]), r["size"], r["mtime_ns"]) as f:
                    make_thumbnail(f, dest, size)
        except (NotAnImage, OSError, KeyError, zipfile.BadZipFile, StillFailed):
            return Response(PLACEHOLDER_SVG, media_type="image/svg+xml", headers={"Cache-Control": "max-age=300"})
        return None

    @app.get("/thumb/{file_id}")
    async def thumb(request: Request, file_id: int, s: int = 320):
        # Async only to wait for a slot without a thread: every file and
        # database read runs in a thread (deedoop-event-loop: never SQLite here).
        size = 160 if s <= 160 else 320 if s <= 320 else 640
        r = await run_in_threadpool(thumb_row, file_id)
        if r is None or (r["ext"] not in THUMB_EXTS and r["ext"] not in av.VIDEO_EXTS):
            return Response(status_code=404)
        if not queries.can_thumb(r):
            return Response(PLACEHOLDER_SVG, media_type="image/svg+xml", headers={"Cache-Control": "max-age=300"})
        dest = cfg.thumbs_dir / str(size) / f"{file_id % 256:02x}" / f"{file_id}-{r['mtime_ns']}-{r['size']}.jpg"
        if not await run_in_threadpool(cached_thumb, dest):
            async with thumb_slots:
                if await request.is_disconnected():
                    return Response(status_code=204)  # the page was left: nobody waits for it
                answer = await anyio.to_thread.run_sync(make_thumb, file_id, r, dest, size)
            if answer is not None:
                return answer
        return FileResponse(dest, media_type="image/jpeg", headers={"Cache-Control": "max-age=86400"})

    still_slots = threading.BoundedSemaphore(2)  # a folder of videos starts at most two ffmpeg runs at a time

    def video_still(file_id: int) -> Path | None:
        """A 640-pixel JPEG of a frame from a loose video, made once with ffmpeg
        and cached beside the thumbnails (DEEDOOP_THUMBS: /config or /tmp). It
        works for every video ffmpeg decodes, including AVI, WMV and other
        formats a browser cannot play, and the thumbnails of every size are
        made from it, so a video is read once. Read-only (SC1); the path reaches
        ffmpeg only through the checks in ``av`` (SC3). None when the file is
        not an indexed, unchanged, present video; StillFailed when ffmpeg finds
        no frame."""
        c = conn()
        try:
            r = c.execute("SELECT f.dir, f.name, f.ext, f.size, f.mtime_ns, f.container_id, f.state, r.path, "
                          "av.duration FROM files f JOIN roots r ON r.id = f.root_id "
                          "LEFT JOIN av ON av.file_id = f.id WHERE f.id = ? AND r.enabled = 1",
                          (file_id,)).fetchone()
        finally:
            c.close()
        if r is None or r["container_id"] or r["state"] != "present" or r["ext"] not in av.VIDEO_EXTS:
            return None
        folder = cfg.thumbs_dir / "poster" / f"{file_id % 256:02x}"
        dest = folder / f"{file_id}-{r['mtime_ns']}-{r['size']}.jpg"
        if dest.exists():
            return dest
        path = Path(r["path"]) / r["dir"] / r["name"]
        try:
            st = path.lstat()  # a symlink swapped in after the scan is not followed
        except OSError:
            return None
        if path.is_symlink() or not path.is_file() or (st.st_size, st.st_mtime_ns) != (r["size"], r["mtime_ns"]):
            return None
        # The middle of the video when the scan knows its length, else a few
        # seconds in; the first frame when that finds none (a short clip).
        t = (r["duration"] or 0) / 2 or 5.0
        with still_slots:
            if dest.exists():  # another request made it while this one waited
                return dest
            data = b""
            for at in (t, 0.0):
                try:
                    data = av.poster(str(path), at)
                except (OSError, RuntimeError, ValueError):
                    data = b""
                if data.startswith(b"\xff\xd8"):
                    break
            if not data.startswith(b"\xff\xd8"):
                raise StillFailed(r["name"])
            folder.mkdir(parents=True, exist_ok=True)
            for old in folder.glob(f"{file_id}-*.jpg"):  # the file changed since
                old.unlink(missing_ok=True)
            tmp = dest.with_suffix(".tmp")
            tmp.write_bytes(data)
            tmp.replace(dest)
        return dest

    @app.get("/media/{file_id}")
    def media_file(file_id: int):
        """Play a song or video in the file page. Read-only, loose files only,
        audio and video types only, served with range requests (SC1: a GET
        that reads, never writes)."""
        c = conn()
        try:
            r = c.execute("SELECT f.dir, f.name, f.ext, f.size, f.mtime_ns, f.container_id, f.state, r.path "
                          "FROM files f JOIN roots r ON r.id = f.root_id WHERE f.id = ? AND r.enabled = 1",
                          (file_id,)).fetchone()
        finally:
            c.close()
        if r is None or r["container_id"] or r["state"] != "present" or r["ext"] not in av.PLAYABLE:
            return Response(status_code=404)
        path = Path(r["path"]) / r["dir"] / r["name"]
        try:
            st = path.lstat()  # a symlink swapped in after the scan is not followed
        except OSError:
            return Response(status_code=404)
        if not path.is_file() or path.is_symlink() or (st.st_size, st.st_mtime_ns) != (r["size"], r["mtime_ns"]):
            return Response(status_code=404)
        return FileResponse(path, media_type=av.PLAYABLE[r["ext"]], headers={"Cache-Control": "private, max-age=3600"},
                            content_disposition_type="inline")

    @app.get("/review", response_class=HTMLResponse)
    def review(request: Request, view: str = "queue", done: str = "", kind: str = "photos", msg: str = ""):
        c = conn()
        try:
            s = db.get_settings(c)
            t = threshold_of(s)
            decided = view == "decided"
            # Saved by the jobs and kept up to date by each decision (totals.py);
            # at another closeness they are "–" until the recount job ends.
            rc = review_totals(c, t)
            photo_counts, media_counts = rc.get("photos"), rc.get("media")
            if kind == "media":
                sort = review_sort.valid(s.get("review_media_sort"))
                pairs = [p for p in (queries.media_pair_view(c, r) for r in media_similar.queue(
                    c, decided=decided, limit=100 if decided else 2, sort=sort)) if p]
                for p in pairs:
                    for side in (p["a"], p["b"]):
                        side["play"] = av.plays_in_browser(side["ext"], side["vcodec"])
                return render(request, "review_media.html", pairs=pairs, view="decided" if decided else "queue",
                              counts=media_counts, photo_counts=photo_counts, settings=s,
                              decisions=media_similar.DECISIONS, done=done, msg=msg, sort=sort,
                              sorts=review_sort.SORTS, media_on="media_similar" in scanners.methods(s))
            sort = review_sort.valid(s.get("review_sort"))
            pairs = [p for p in (queries.pair_view(c, r) for r in similar.queue(
                c, t, decided=decided, limit=100 if decided else 2, sort=sort)) if p]
            return render(request, "review.html", pairs=pairs, view="decided" if decided else "queue",
                          sort=sort, sorts=review_sort.SORTS,
                          counts=photo_counts, threshold=t, settings=s, decisions=similar.DECISIONS,
                          done=done, msg=msg, max_distance=similar.MAX_DISTANCE, media_counts=media_counts)
        finally:
            c.close()

    @app.post("/review/sort")
    def review_sort_set(sort: str = Form(...), kind: str = Form("photos")):
        """Remember the order of the Review queue for this kind (a setting, so it
        stays until changed). SC7: only names from our own lists are stored or
        put in the redirect."""
        media = kind == "media"
        chosen = review_sort.valid(sort)
        c = conn()
        try:
            db.set_settings(c, {"review_media_sort" if media else "review_sort": chosen})
        finally:
            c.close()
        return RedirectResponse(_with_msg("/review?kind=media" if media else "/review",
                                          f"Sorted: {review_sort.SORTS[chosen]}"), status_code=303)

    @app.post("/review/media/decide")
    def review_media_decide(a: int = Form(...), b: int = Form(...), decision: str = Form(...)):
        c = conn()
        try:
            with totals.review_change(c, "media_similar", media_similar.pair_key(c, a, b)) as regroup:
                ok = media_similar.decide(c, a, b, decision)
                if ok and decision != "later":
                    media_similar.rebuild_around(c, a, b)
                    regroup()
        finally:
            c.close()
        # SC7: the redirect carries only a name from our own list, never the posted text.
        done = next((d for d in media_similar.DECISIONS if d == decision), "") if ok else ""
        return RedirectResponse(f"/review?kind=media&done={done}", status_code=303)

    @app.post("/review/media/undo")
    def review_media_undo(a: int = Form(...), b: int = Form(...)):
        c = conn()
        try:
            with totals.review_change(c, "media_similar", media_similar.pair_key(c, a, b)) as regroup:
                media_similar.undo(c, a, b)
                media_similar.rebuild_around(c, a, b)
                regroup()
        finally:
            c.close()
        return RedirectResponse(_with_msg("/review?kind=media&view=decided", "Decision undone"), status_code=303)

    @app.get("/poster/{file_id}")
    def poster(file_id: int):
        """A frame from the middle of a video, for the review queue (milestone 8)
        and the players' poster. Read-only; made once with ffmpeg and cached like
        thumbnails (SC1, SC3)."""
        try:
            dest = video_still(file_id)
        except (OSError, StillFailed):
            return Response(PLACEHOLDER_SVG, media_type="image/svg+xml", headers={"Cache-Control": "max-age=300"})
        if dest is None:
            return Response(status_code=404)
        return FileResponse(dest, media_type="image/jpeg", headers={"Cache-Control": "max-age=86400"})

    @app.post("/review/decide")
    def review_decide(a: int = Form(...), b: int = Form(...), decision: str = Form(...)):
        c = conn()
        try:
            t = threshold_of(db.get_settings(c))
            with totals.review_change(c, "similar", similar.pair_key(c, a, b), t) as regroup:
                ok = similar.decide(c, a, b, decision)
                if ok and decision != "later":
                    similar.rebuild_similar_around(c, t, a, b)
                    regroup()
        finally:
            c.close()
        return RedirectResponse(f"/review?done={_q(decision) if ok else ''}", status_code=303)

    @app.post("/review/undo")
    def review_undo(a: int = Form(...), b: int = Form(...)):
        c = conn()
        try:
            t = threshold_of(db.get_settings(c))
            with totals.review_change(c, "similar", similar.pair_key(c, a, b), t) as regroup:
                similar.undo(c, a, b)
                similar.rebuild_similar_around(c, t, a, b)
                regroup()
        finally:
            c.close()
        return RedirectResponse(_with_msg("/review?view=decided", "Decision undone"), status_code=303)

    @app.post("/review/threshold")
    def review_threshold(threshold: int = Form(...), view: str = Form("queue")):
        c = conn()
        try:
            t = max(0, min(threshold, similar.MAX_DISTANCE))
            db.set_settings(c, {"similar_threshold": t})
            similar.rebuild_similar_groups(c, t)
            refresh_coverage(c, t)
            totals.after_review(c, "similar")
            # Other pairs are in or out at this closeness: the Review counts are
            # worked out again by a job, not by this page (totals.py).
            if not c.execute("SELECT 1 FROM jobs WHERE type = 'recount' AND state = 'queued'").fetchone():
                db.enqueue_job(c, "recount")
        finally:
            c.close()
        worker.wake()
        return RedirectResponse(_with_msg(f"/review?view={'decided' if view == 'decided' else 'queue'}",
                                          f"Match closeness set to {t}"), status_code=303)

    @app.get("/archives", response_class=HTMLResponse)
    def archives_page(request: Request):
        c = conn()
        try:
            return render(request, "archives.html", archives=queries.archive_list(c), settings=db.get_settings(c))
        finally:
            c.close()

    def _archive_threshold(s: dict) -> int | None:
        return threshold_of(s) if s["similar_matching"] and scanners.active(s, "photo") else None

    def _archive_sets(rows: list[dict]) -> list[dict]:
        """Parts of the same Takeout shown together on the removal screen."""
        out: dict[str, dict] = {}
        for r in rows:
            key = r["takeout_set"] or f"file:{r['file_id']}"
            e = out.setdefault(key, {"label": queries._set_label(r) if r["takeout_set"] else r["name"],
                                     "id": r["file_id"], "parts": [], "size": 0, "members": 0, "json_files": 0,
                                     "image": 0, "similar": 0, "level": "exact"})
            e["parts"].append(r)
            e["size"] += r["size"]
            e["members"] += r["members"]
            e["json_files"] += r["json_files"]
            e["image"] += r["counts"].get("image", 0)
            e["similar"] += r["counts"].get("similar", 0)
            if r["members"] and r["level"] != "exact":
                e["level"] = "similar"
        return list(out.values())

    @app.get("/archives/remove", response_class=HTMLResponse)
    def archives_remove_page(request: Request, level: str = "", id: int = 0, error: str = ""):
        """Confirm removing archives that are already fully on disk: the ones the
        saved counts show (changes.covered_archives), checked in full just before
        each is removed."""
        c = conn()
        try:
            s = db.get_settings(c)
            t = _archive_threshold(s)
            ids = [p["file_id"] for p in queries.archive_parts(c, id)] if id else None
            if level not in ("exact", "similar"):
                level = "exact"
                if ids and not changes.covered_archives(c, "exact", t, ids):
                    level = "similar"
            if level == "similar" and t is None:
                level = "exact"
            rows = changes.covered_archives(c, level, t, ids)
            if level == "similar" or t is None:
                more_similar = 0
            elif ids:
                more_similar = len(_archive_sets(
                    [r for r in changes.covered_archives(c, "similar", t, ids) if r["level"] != "exact"]))
            else:
                # The count the Archives tab shows: the similar photos of each are
                # checked against Review on the other level's page, not here.
                more_similar = sum(1 for e in queries.archive_list(c) if e["level"] == "similar")
            sets = _archive_sets(rows)
            return render(request, "archive_remove.html", sets=sets, level=level, levels=LEVELS, one=id,
                          similar_on=t is not None, more_similar=more_similar,
                          total=sum(e["size"] for e in sets), gate=changes.gate(c, cfg.mnt), modes=changes.MODES,
                          error=error, **job_view(c))
        finally:
            c.close()

    @app.post("/archives/remove")
    def archives_remove(request: Request, level: str = Form("exact"),
                        file_id: Annotated[list[int] | None, Form()] = None, one: int = Form(0),
                        mode: str = Form("quarantine"), confirm: str = Form(""),
                        password: Annotated[str, Form(max_length=auth.MAX_PASSWORD)] = ""):
        # The way back is built from fixed strings only (SC7): never from the posted level.
        back = "/archives/remove?level=similar" if level == "similar" else "/archives/remove?level=exact"
        if one > 0:
            back += f"&id={int(one)}"
        if mode == "delete" and confirm.strip().lower() != "delete":
            return RedirectResponse(_with_msg(back, "Type DELETE to confirm a permanent delete", "error"),
                                    status_code=303)
        if not file_id:
            return RedirectResponse(_with_msg(back, "Nothing to remove", "error"), status_code=303)
        c = conn()
        try:
            if mode == "delete" and (err := _confirm(request, c, password)):
                return RedirectResponse(_with_msg(back, err, "error"), status_code=303)
            aid = changes.create_archive_removal(c, cfg.mnt, mode, level, _archive_threshold(db.get_settings(c)),
                                                 file_id)
            _who(request, c, aid)
        except changes.ChangeError as e:
            return RedirectResponse(_with_msg(back, str(e), "error"), status_code=303)
        finally:
            c.close()
        worker.wake()
        return RedirectResponse(f"/changes/{aid}", status_code=303)

    @app.get("/archives/{file_id}", response_class=HTMLResponse)
    def archive_page(request: Request, file_id: int, status: str = "new", album: str = "", page: Page = 1):
        c = conn()
        try:
            parts = queries.archive_parts(c, file_id)
            if not parts:
                return Response("No such archive in the index", status_code=404)
            s = db.get_settings(c)
            members = queries.archive_members(c, parts, threshold_of(s) if s["similar_matching"] else None)
        finally:
            c.close()
        status = status if status in queries.STATUSES or status == "all" else "new"
        shown = [m for m in members if (status == "all" or m["status"] == status
                                        or (status == "new" and m["status"] == "unreadable"))
                 and (not album or queries.album_of(m["dir"]) == album)]
        per_page = 120
        pages = max(1, -(-len(shown) // per_page))
        page = min(max(page, 1), pages)
        counts = {k: sum(1 for m in members if m["status"] == k) for k in queries.STATUSES}
        first = parts[0]
        label = queries._set_label(first) if first["takeout_set"] else first["name"]
        n = len(members)
        on_disk = counts["exact"] + counts["image"] + counts["similar"]
        level = level_of(counts, n, sum(1 for p in parts if p["error"]))
        return render(request, "archive.html", parts=parts, level=level,
                      exact_pct=100 * counts["exact"] // n if n else 0, any_pct=100 * on_disk // n if n else 0, label=label, albums=queries.albums(members),
                      shown=shown[(page - 1) * per_page:page * per_page], total_shown=len(shown), status=status,
                      album=album, counts=counts, statuses=queries.STATUSES, page=page, pages=pages,
                      file_id=file_id, total=len(members),
                      new_bytes=sum(m["size"] for m in members if m["status"] in ("new", "unreadable")),
                      qs=_q_params(status=status if status != "new" else "", album=album))

    # -- reorganise (milestone 5: plans only, nothing is moved) ---------------------

    def _plan_inputs(c, loc, dir, q, kind, year, camera, no_gps, no_date, dups):
        locs = queries.locations(c)
        if not loc and locs:
            loc = locs[0]["key"]
        flt = queries.BrowseFilter(loc=loc, dir=dir.strip("/"), q=q, kind=kind, year=year, camera=camera,
                                   no_gps=bool(no_gps), no_date=bool(no_date), dups=bool(dups))
        source = {"loc": loc, "dir": flt.dir, "q": q, "kind": kind, "year": year, "camera": camera,
                  "no_gps": no_gps, "no_date": no_date, "dups": dups}
        return locs, flt, source

    def _run_preview(c, flt, rule):
        rows = queries.selection(c, flt, limit=PLAN_LIMIT + 1)
        capped = len(rows) > PLAN_LIMIT
        return plans.preview(c, cfg.mnt, rows[:PLAN_LIMIT], rule), capped

    @app.get("/reorganize", response_class=HTMLResponse)
    def reorganize(request: Request, loc: str = "", dir: str = "", q: str = "", kind: str = "", year: str = "",
                   camera: str = "", no_gps: str = "", no_date: str = "", dups: str = "", template: str = "",
                   fallback: str = "undated", conflicts: str = "rename", status: str = "", page: Page = 1):
        c = conn()
        try:
            locs, flt, source = _plan_inputs(c, loc, dir, q, kind, year, camera, no_gps, no_date, dups)
            rule = plans.Rule(template.strip() or plans.DEFAULT_TEMPLATE, fallback, conflicts)

            def build(c2) -> dict:
                try:
                    items, capped = _run_preview(c2, flt, rule)
                    return {"items": items, "capped": capped, "error": ""}
                except plans.RuleError as e:
                    return {"items": [], "capped": False, "error": str(e)}

            # Up to 50,000 files: built in the background (kept in memory for the
            # pages and status tabs of the same preview), the form shows at once.
            key = "preview:" + _q_params(**source, template=rule.template, fallback=fallback, conflicts=conflicts)
            preview = sums.get(c, key, build, persist=False) if locs else summaries_mod.Snap(key, None, 0.0, True)
            built = preview.value or {"items": [], "capped": False, "error": ""}
            items, capped, error = built["items"], built["capped"], built["error"]
            base = next((x["user_path"] for x in locs if x["key"] == flt.loc), "")
        finally:
            c.close()
        summ = plans.summary(items)
        shown = [i for i in items if not status or i.status == status]
        per_page = 200
        pages = max(1, -(-len(shown) // per_page))
        page = min(max(page, 1), pages)
        src_qs = _q_params(**source)
        rule_qs = _q_params(template=rule.template, fallback=fallback if fallback != "undated" else "",
                            conflicts=conflicts if conflicts != "rename" else "")
        return render(request, "reorganize.html", locs=locs, flt=flt, source=source, rule=rule, error=error,
                      preview=preview, heavy=([preview], ["plan-preview"]),
                      summ=summ, shown=shown[(page - 1) * per_page:page * per_page], total_shown=len(shown),
                      status=status, page=page, pages=pages, capped=capped, limit=PLAN_LIMIT, base=base,
                      statuses=plans.STATUS, presets=plans.PRESETS, tokens=plans.TOKENS,
                      fallbacks=plans.FALLBACKS, conflict_opts=plans.CONFLICTS, src_qs=src_qs, rule_qs=rule_qs)

    @app.post("/reorganize/save")
    def reorganize_save(loc: str = Form(""), dir: str = Form(""), q: str = Form(""), kind: str = Form(""),
                        year: str = Form(""), camera: str = Form(""), no_gps: str = Form(""),
                        no_date: str = Form(""), dups: str = Form(""), template: str = Form(...),
                        fallback: str = Form("undated"), conflicts: str = Form("rename"), name: str = Form("")):
        c = conn()
        try:
            _locs, flt, source = _plan_inputs(c, loc, dir, q, kind, year, camera, no_gps, no_date, dups)
            rule = plans.Rule(template.strip(), fallback, conflicts)
            try:
                items, _capped = _run_preview(c, flt, rule)
            except plans.RuleError:
                return RedirectResponse("/reorganize?" + _q_params(**source, template=template), status_code=303)
            pid = plans.save(c, name or rule.template, rule, source, items)
        finally:
            c.close()
        return RedirectResponse(f"/plans/{pid}?saved=1", status_code=303)

    @app.get("/plans", response_class=HTMLResponse)
    def plans_page(request: Request):
        c = conn()
        try:
            return render(request, "plans.html", plans=plans.list_plans(c), statuses=plans.STATUS)
        finally:
            c.close()

    @app.get("/plans/{plan_id}", response_class=HTMLResponse)
    def plan_page(request: Request, plan_id: int, status: str = "", page: Page = 1, saved: str = "",
                  checked: str = "", error: str = ""):
        c = conn()
        try:
            p = plans.get_plan(c, plan_id)
            if p is None:
                return Response("No such plan", status_code=404)
            per_page = 200
            items, total = plans.plan_items(c, plan_id, status, page, per_page)
            folders = plans.plan_folders(c, plan_id)
            gate = changes.gate(c, cfg.mnt)
            applied = c.execute("SELECT id, state, created_at FROM actions WHERE plan_id = ? ORDER BY id DESC",
                                (plan_id,)).fetchall()
        finally:
            c.close()
        pages = max(1, -(-total // per_page))
        return render(request, "plan.html", p=p, items=items, total=total, status=status, page=page, pages=pages,
                      statuses=plans.STATUS, folders=folders, saved=saved, checked=checked, error=error,
                      gate=gate, applied=applied,
                      src_qs=_q_params(**p["source"], template=p["rule"]["template"],
                                       fallback=p["rule"]["fallback"], conflicts=p["rule"]["conflicts"]))

    @app.post("/plans/{plan_id}/recheck")
    def plan_recheck(plan_id: int):
        c = conn()
        try:
            res = plans.recheck(c, plan_id)
        finally:
            c.close()
        return RedirectResponse(f"/plans/{plan_id}?checked={res['stale']}", status_code=303)

    @app.post("/plans/{plan_id}/delete")
    def plan_delete(plan_id: int):
        c = conn()
        try:
            with db.Tx(c):
                c.execute("DELETE FROM plans WHERE id = ?", (plan_id,))
        finally:
            c.close()
        return RedirectResponse("/plans", status_code=303)

    @app.get("/plans/{plan_id}/export.csv")
    def plan_export(plan_id: int):
        c = conn()
        try:
            p = plans.get_plan(c, plan_id)
            if p is None:
                return Response(status_code=404)
            body = "".join(plans.export_csv(c, plan_id))
        finally:
            c.close()
        return Response(body, media_type="text/csv", headers={
            "Content-Disposition": f'attachment; filename="deedoop-plan-{plan_id}.csv"'})

    # -- changes (milestone 6) -----------------------------------------------------

    def _back(back: str, default: str = "/duplicates") -> str:
        return safe_next(back, default)

    @app.post("/marks/group")
    def marks_group(group_id: int = Form(...), keep: int = Form(...), back: str = Form("")):
        c = conn()
        try:
            n = changes.mark_group(c, group_id, keep)
        finally:
            c.close()
        return RedirectResponse(_with_msg(_back(back), f"{n} marked for removal"), status_code=303)

    @app.post("/marks/group/{group_id}/all")
    def marks_group_all(group_id: int, files: Annotated[str, Form(max_length=200_000, pattern=r"^[0-9,]*$")],
                        back: str = Form("")):
        shown = {int(x) for x in files.split(",") if x}  # SC7: digits and commas only, bounded
        c = conn()
        try:
            n = changes.mark_group_all(c, group_id, shown)
        except changes.GroupChanged as e:
            return RedirectResponse(_with_msg(_back(back), str(e), "error"), status_code=303)
        finally:
            c.close()
        return RedirectResponse(_with_msg(_back(back), f"{n} marked for removal; no copy will be kept"), status_code=303)

    @app.post("/marks/group/{group_id}/clear")
    def marks_group_clear(group_id: int, back: str = Form("")):
        c = conn()
        try:
            changes.unmark_group(c, group_id)
        finally:
            c.close()
        return RedirectResponse(_with_msg(_back(back), "Marks cleared for this group"), status_code=303)

    @app.post("/marks/bulk")
    def marks_bulk(method: str = Form("exact"), category: str = Form(""), q: str = Form(""), min_mb: Annotated[float, Form(ge=0, le=1e9)] = 0,
                   disk: str = Form(""), rule: str = Form("suggested"), text: str = Form(""), back: str = Form("")):
        if rule not in changes.KEEPER_RULES or method == "similar":
            return RedirectResponse(_back(back), status_code=303)
        flt = queries.GroupFilter(method=method, category=category, q=q, min_size=int(min_mb * 1e6), disk=disk,
                                  per_page=10**9)
        c = conn()
        try:
            groups, _total, _wasted = queries.list_groups(c, flt)
            res = changes.mark_groups(c, [g["id"] for g in groups], rule, text.strip())
        finally:
            c.close()
        msg = f"{res['files']:,} copies in {res['groups']:,} groups marked for removal"
        if res["left"]:
            msg += f"; {res['left']:,} groups left alone (no copy matched the rule)"
        return RedirectResponse(_with_msg(_back(back), msg), status_code=303)

    @app.post("/marks/reviewed")
    def marks_reviewed():
        c = conn()
        try:
            s = db.get_settings(c)
            n = changes.mark_reviewed(c, threshold_of(s), s)
        finally:
            c.close()
        return RedirectResponse(_with_msg("/changes", f"{n} copies from Review marked for removal"), status_code=303)

    @app.post("/marks/clear")
    def marks_clear(file_id: Annotated[list[int] | None, Form()] = None, everything: str = Form("")):
        c = conn()
        try:
            changes.clear_marks(c, None if everything else (file_id or []))
        finally:
            c.close()
        return RedirectResponse(_with_msg("/changes", "All marks cleared" if everything else "Kept: no longer marked"),
                                status_code=303)

    @app.get("/changes", response_class=HTMLResponse)
    def changes_page(request: Request, page: Page = 1, msg: str = "", error: str = ""):
        per_page = 200
        c = conn()
        try:
            summ = changes.marks_summary(c)  # the marks table alone: quick, always true
            gate = changes.gate(c, cfg.mnt)
            # Which marked copies sit outside the writable folders, shown before
            # anything starts (SC2); only while changes are possible at all.
            where = gate["where"] if gate["open"] else None
            rows = changes.marked(c, per_page, (max(page, 1) - 1) * per_page, where)
            # What a removal would skip looks at the folders of the marks on disk
            # (issue #79). Worked out here, from the marks (a few thousand rows
            # and their folders, once each); past PREVIEW_MARKS the removal
            # itself skips and lists them. Nothing counts in the background.
            check = where is not None and 0 < summ["files"]
            preview = changes.removal_preview(c, cfg.mnt) if check and summ["files"] <= PREVIEW_MARKS else None
            return render(request, "changes.html", gate=gate, summ=summ, rows=rows, preview=preview,
                          too_many_to_check=check and preview is None,
                          page=page, pages=max(1, -(-summ["files"] // per_page)),
                          reviewed=reviewed_removals(c),
                          actions=changes.list_actions(c), modes=changes.MODES, msg=msg, error=error, **job_view(c))
        finally:
            c.close()

    @app.post("/changes/remove")
    def changes_remove(request: Request, mode: str = Form("quarantine"), confirm: str = Form(""),
                       password: Annotated[str, Form(max_length=auth.MAX_PASSWORD)] = ""):
        if mode == "delete" and confirm.strip().lower() != "delete":
            return RedirectResponse(_with_msg("/changes", "Type DELETE to confirm a permanent delete", "error"),
                                    status_code=303)
        c = conn()
        try:
            if mode == "delete" and (err := _confirm(request, c, password)):
                return RedirectResponse(_with_msg("/changes", err, "error"), status_code=303)
            aid = changes.create_removal(c, cfg.mnt, mode)
            _who(request, c, aid)
        except changes.ChangeError as e:
            return RedirectResponse(_with_msg("/changes", str(e), "error"), status_code=303)
        finally:
            c.close()
        worker.wake()
        return RedirectResponse(f"/changes/{aid}", status_code=303)

    @app.get("/changes/{action_id}", response_class=HTMLResponse)
    def change_page(request: Request, action_id: int, status: str = "", page: Page = 1, msg: str = "",
                    error: str = ""):
        c = conn()
        try:
            a = changes.get_action(c, action_id)
            if a is None:
                return Response("No such change", status_code=404)
            per_page = 200
            items, total, counts = changes.action_items(c, action_id, status, page, per_page)
            return render(request, "change.html", a=a, items=items, total=total, counts=counts, status=status,
                          page=page, pages=max(1, -(-total // per_page)), statuses=changes.ITEM_STATUS,
                          modes=changes.MODES, gate=changes.gate(c, cfg.mnt), msg=msg, error=error, **job_view(c))
        finally:
            c.close()

    @app.post("/changes/{action_id}/undo")
    def change_undo(action_id: int):
        c = conn()
        try:
            changes.request_undo(c, cfg.mnt, action_id)
        except changes.ChangeError as e:
            return RedirectResponse(_with_msg(f"/changes/{action_id}", str(e), "error"), status_code=303)
        finally:
            c.close()
        worker.wake()
        return RedirectResponse(_with_msg(f"/changes/{action_id}", "Undo started"), status_code=303)

    @app.post("/changes/{action_id}/purge")
    def change_purge(request: Request, action_id: int, confirm: str = Form(""),
                     password: Annotated[str, Form(max_length=auth.MAX_PASSWORD)] = ""):
        if not confirm:
            return RedirectResponse(_with_msg(f"/changes/{action_id}", "Tick the box to confirm", "error"),
                                    status_code=303)
        c = conn()
        try:
            if err := _confirm(request, c, password):
                return RedirectResponse(_with_msg(f"/changes/{action_id}", err, "error"), status_code=303)
            changes.request_purge(c, cfg.mnt, action_id)
        except changes.ChangeError as e:
            return RedirectResponse(_with_msg(f"/changes/{action_id}", str(e), "error"), status_code=303)
        finally:
            c.close()
        worker.wake()
        return RedirectResponse(_with_msg(f"/changes/{action_id}", "Emptying the quarantine"), status_code=303)

    @app.post("/plans/{plan_id}/apply")
    def plan_apply(request: Request, plan_id: int, confirm: str = Form("")):
        if not confirm:
            return RedirectResponse(f"/plans/{plan_id}?error=" + _q("Tick the box to confirm"), status_code=303)
        c = conn()
        try:
            aid = changes.create_move(c, cfg.mnt, plan_id)
            _who(request, c, aid)
        except changes.ChangeError as e:
            return RedirectResponse(f"/plans/{plan_id}?error=" + _q(str(e)), status_code=303)
        finally:
            c.close()
        worker.wake()
        return RedirectResponse(f"/changes/{aid}", status_code=303)

    @app.get("/same-path", response_class=HTMLResponse)
    def same_path(request: Request):
        c = conn()
        try:
            snap = totals.read(c, "checks")
            return render(request, "same_path.html", checks=snap, rows=(snap.value or {}).get("rows", []),
                          errors=(snap.value or {}).get("errors", []), totals_at=snap)
        finally:
            c.close()

    @app.get("/log", response_class=HTMLResponse)
    def scan_log(request: Request, job: Annotated[int, Query(ge=APP_LOG)] = 0,
                 level: Annotated[str, Query(max_length=8)] = "all", partial: bool = False):
        """The scan log of one job (milestone 7.5); the latest job by default.
        ``job=-1``: what deedoop itself did outside any job (applog.py)."""
        c = conn()
        try:
            jobs = c.execute("SELECT id, type, state, started_at, finished_at FROM jobs "
                             "WHERE started_at IS NOT NULL ORDER BY id DESC LIMIT ?", (db.LOG_KEEP_JOBS,)).fetchall()
            level = level if level in db.LOG_LEVELS else "all"
            if job == APP_LOG:
                chosen: Any = {"id": APP_LOG, "app": True}
                rows, skipped = applog.lines(db.LOG_LEVELS[level])[-LOG_PAGE_LINES:], 0
            else:
                chosen = next((j for j in jobs if j["id"] == job), jobs[0] if jobs else None)
                rows, skipped = db.job_log_view(c, chosen["id"], level, LOG_PAGE_LINES) if chosen else ([], 0)
            running = bool(chosen and job != APP_LOG and chosen["state"] in ("queued", "running"))
            ctx = {"jobs": jobs, "job": chosen, "rows": rows, "level": level, "skipped": skipped,
                   "head": db.LOG_HEAD, "running": running, "limit": LOG_PAGE_LINES}
            if partial:
                return templates.TemplateResponse(request, "_log.html", ctx)
            return render(request, "log.html", **ctx)
        finally:
            c.close()

    @app.get("/export/duplicates.{fmt}")
    def export(fmt: str, method: str = "exact", category: str = "", q: str = "", min_mb: MinMb = 0, disk: str = "",
               archives: str = ""):
        flt = queries.GroupFilter(method=method, category=category, q=q, min_size=int(min_mb * 1e6), disk=disk,
                                  archives=bool(archives))
        if fmt not in ("csv", "json"):
            return Response(status_code=404)
        c = conn()

        def gen():
            try:
                yield from (queries.export_csv(c, flt) if fmt == "csv" else queries.export_json(c, flt))
            finally:
                c.close()

        stamp = dt.datetime.now().strftime("%Y%m%d-%H%M")
        media = "text/csv" if fmt == "csv" else "application/json"
        return StreamingResponse(gen(), media_type=media, headers={
            "Content-Disposition": f'attachment; filename="deedoop-duplicates-{stamp}.{fmt}"'})

    # -- scan controls ----------------------------------------------------------

    @app.post("/scan/start")
    def scan_start():
        c = conn()
        try:
            if not db.get_settings(c)["shares"] and not c.execute(
                    "SELECT 1 FROM roots WHERE enabled = 1 AND source != 'share' LIMIT 1").fetchone():
                # Nothing to read: say so instead of a scan that "finishes" at once.
                return RedirectResponse("/?notice=noshares", status_code=303)
            if c.execute("SELECT 1 FROM jobs WHERE type = 'scan' AND state IN ('queued', 'running')").fetchone():
                return RedirectResponse("/", status_code=303)
            blocker = db.active_job(c)
            # Another job (a benchmark, a change, regrouping) is running: the scan
            # waits in the queue behind it instead of being silently dropped.
            db.enqueue_job(c, "scan")
        finally:
            c.close()
        worker.wake()
        return RedirectResponse("/?notice=queued" if blocker else "/", status_code=303)

    @app.post("/scan/pause")
    def scan_pause():
        worker.pause()
        return RedirectResponse("/", status_code=303)

    @app.post("/scan/resume")
    def scan_resume():
        worker.resume()
        return RedirectResponse("/", status_code=303)

    # A job interrupted by a restart (restarts.py): carry on, or leave it stopped.
    @app.post("/notice/{notice_id}/resume")
    def notice_resume(notice_id: int):
        c = conn()
        try:
            restarts.resume(c, notice_id)
        finally:
            c.close()
        worker.wake()
        return RedirectResponse("/", status_code=303)

    @app.post("/notice/{notice_id}/dismiss")
    def notice_dismiss(notice_id: int):
        c = conn()
        try:
            restarts.dismiss(c, notice_id)
        finally:
            c.close()
        return RedirectResponse("/", status_code=303)

    @app.post("/scan/stop")
    def scan_stop():
        c = conn()
        try:
            # A job still waiting in the queue is simply cancelled.
            c.execute("UPDATE jobs SET state = 'stopped', finished_at = strftime('%s','now') "
                      "WHERE state = 'queued'")
        finally:
            c.close()
        worker.stop()
        return RedirectResponse("/", status_code=303)

    # -- API ------------------------------------------------------------------

    @app.get("/api/status")
    def api_status():
        c = conn()
        try:
            v = job_view(c)
            snap, stats = live_stats(c)
            return JSONResponse({"version": __version__, "build": build_label(), "stats": stats, "fresh": snap.fresh,
                                 "active": v["active"], "live": v["live"], "paused": v["paused"]})
        finally:
            c.close()

    @app.get("/healthz")
    def healthz():
        return {"ok": True}

    return app


PLAN_LIMIT = 50_000  # files in one preview; narrow the folder or filters for more

class StillFailed(Exception):
    """ffmpeg found no frame to show for a video."""


PLACEHOLDER_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 40 30"><rect width="40" height="30" fill="#8884"/>'
    '<path d="M8 22l8-9 6 6 4-4 6 7z" fill="#8888"/></svg>'
)


def threshold_of(settings: dict) -> int:
    try:
        return max(0, min(int(settings["similar_threshold"]), similar.MAX_DISTANCE))
    except (TypeError, ValueError):
        return similar.DEFAULT_THRESHOLD


def _q(s: str) -> str:
    from urllib.parse import quote_plus

    return quote_plus(s)


def _used(cached: Path) -> None:
    """A cached thumbnail was served: its date says so, at most once a day, so
    the cache keeps the ones people look at (worker.prune_thumbnails, issue #92)."""
    try:
        if cached.stat().st_mtime < dt.datetime.now().timestamp() - 86400:
            os.utime(cached)
    except OSError:
        pass  # it was trimmed meanwhile: made again next time


@contextmanager
def _open_regular(path: str, size: int | None = None, mtime_ns: int | None = None):
    """A file opened for reading only if it is a regular file, not a symbolic
    link, and (when given) still the size and date the scan saw."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0))
    try:
        st = os.fstat(fd)
        if not stat_mod.S_ISREG(st.st_mode) or (size is not None and (st.st_size, st.st_mtime_ns) != (size, mtime_ns)):
            raise OSError(errno.ENOENT, "not the file the scan saw")
        f = os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise
    with f:
        yield f


def _with_msg(url: str, text: str, key: str = "msg") -> str:
    base, _, frag = url.partition("#")
    sep = "&" if "?" in base else "?"
    return f"{base}{sep}{key}={_q(text)}" + (f"#{frag}" if frag else "")


def _q_params(**kw) -> str:
    from urllib.parse import urlencode

    return urlencode({k: v for k, v in kw.items() if v not in ("", None, 0)})
