"""Sign-in, account management, header/jobbar partials, and health/status endpoints."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from ... import __version__, auth, db, totals
from ...buildinfo import build_label
from ...worker import JOB_NAMES as worker_job_names
from ..context import AppContext, _lines, _q
from ..security import safe_next


def _signed_in_redirect(ctx: AppContext, request: Request, user_id: int, target: str) -> RedirectResponse:
    c = ctx.conn()
    try:
        token = auth.new_session(c, user_id, ctx.ip(request), request.headers.get("user-agent", ""))
    finally:
        c.close()
    resp = RedirectResponse(safe_next(target), status_code=303)
    resp.set_cookie(auth.COOKIE, token, max_age=auth.SESSION_MAX, httponly=True, samesite="strict",
                    secure=ctx.network.is_https(request), path="/")
    return resp


def _public_status(c) -> dict:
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
            # The job a queued scan waits for, by name only: no file names or paths (SC8).
            "blocker": f"{worker_job_names.get(active['type'], 'Job')} #{active['id']}"
            if active and active["type"] != "scan" else "",
            "last_scan": last["finished_at"] if last else None, "last_state": last["state"] if last else "",
            "files": st.get("files", 0), "groups": st.get("groups", 0), "wasted": st.get("total_wasted", 0)}


def _login_page(ctx: AppContext, request: Request, c, *, next: str = "/", error: str = "", ticket: str = ""):
    first_run = not auth.has_admin(c)
    if first_run and not ticket:
        ctx.setup_code.current()  # makes sure a valid code is in the log
    return ctx.templates.TemplateResponse(request, "login.html", {
        "nav": "login", "next": safe_next(next), "error": error, "first_run": first_run,
        "ticket": ticket, "status": _public_status(c), "public_view": request.state.public_view,
        "gate": {"open": False}})


def router(ctx: AppContext) -> APIRouter:
    r = APIRouter()

    @r.get("/login", response_class=HTMLResponse)
    def login_page(request: Request, next: str = "/", error: str = ""):
        if request.state.session is not None:
            return RedirectResponse(safe_next(next), status_code=303)
        c = ctx.conn()
        try:
            return _login_page(ctx, request, c, next=next, error=error)
        finally:
            c.close()

    @r.post("/login")
    def login(request: Request, username: Annotated[str, Form(max_length=64)] = "",
              password: Annotated[str, Form(max_length=auth.MAX_PASSWORD)] = "", next: str = Form("/")):
        c = ctx.conn()
        try:
            try:
                uid = auth.authenticate(c, username, password, ctx.ip(request))
            except auth.AuthError as e:
                return RedirectResponse(f"/login?next={_q(safe_next(next))}&error={_q(str(e))}", status_code=303)
            auth.event(c, "signin", username.strip(), ctx.ip(request))
        finally:
            c.close()
        return _signed_in_redirect(ctx, request, uid, next)

    @r.post("/first-run")
    def first_run(request: Request, code: Annotated[str, Form(max_length=64)] = "",
                  ticket: Annotated[str, Form(max_length=128)] = "",
                  username: Annotated[str, Form(max_length=64)] = "admin",
                  password: Annotated[str, Form(max_length=auth.MAX_PASSWORD)] = "",
                  password2: Annotated[str, Form(max_length=auth.MAX_PASSWORD)] = ""):
        """Two steps. 1: the setup code from the log; a right one returns the
        account form with a ticket. 2: the ticket, user name and password."""
        c = ctx.conn()
        try:
            if auth.has_admin(c):
                return RedirectResponse("/login", status_code=303)
            # Wrong codes and tickets are throttled like wrong passwords.
            wait = auth.lockout_remaining(c, ctx.ip(request))
            if wait:
                return RedirectResponse(f"/login?error={_q('Too many wrong setup codes. Try again later.')}",
                                        status_code=303)
            if not ticket:
                if not ctx.setup_code.check(code):
                    auth.record_failure(c, ctx.ip(request), "(setup code)")
                    return RedirectResponse(
                        f"/login?error={_q('That setup code is wrong or has expired. The current code is in the container log.')}",
                        status_code=303,
                    )
                return _login_page(ctx, request, c, ticket=ctx.setup_code.issue_ticket())
            if not ctx.setup_code.check_ticket(ticket):
                auth.record_failure(c, ctx.ip(request), "(setup code)")
                return RedirectResponse(f"/login?error={_q('That step took too long. Enter the setup code again.')}",
                                        status_code=303)
            if password != password2:
                return _login_page(ctx, request, c, ticket=ticket, error="The two passwords are different.")
            try:
                uid = auth.create_admin(c, username, password)
            except auth.AuthError as e:
                return _login_page(ctx, request, c, ticket=ticket, error=str(e))
            ctx.setup_code.burn()
            auth.event(c, "admin_created", username.strip(), ctx.ip(request), "with the setup code")
        finally:
            c.close()
        return _signed_in_redirect(ctx, request, uid, "/setup")

    @r.post("/logout")
    def logout(request: Request):
        c = ctx.conn()
        try:
            auth.end_session(c, request.cookies.get(auth.COOKIE))
            auth.event(c, "signout", request.state.session.username, ctx.ip(request))
        finally:
            c.close()
        resp = RedirectResponse("/login", status_code=303)
        resp.delete_cookie(auth.COOKIE, path="/")
        return resp

    @r.post("/account/password")
    def account_password(request: Request, current: Annotated[str, Form(max_length=auth.MAX_PASSWORD)] = "",
                         password: Annotated[str, Form(max_length=auth.MAX_PASSWORD)] = "",
                         password2: Annotated[str, Form(max_length=auth.MAX_PASSWORD)] = ""):
        sess = request.state.session
        c = ctx.conn()
        try:
            try:
                auth.authenticate(c, sess.username, current, ctx.ip(request))
            except auth.AuthError as e:
                return RedirectResponse(f"/setup?error={_q('Current password: ' + str(e))}#account", status_code=303)
            if password != password2:
                return RedirectResponse(f"/setup?error={_q('The two new passwords are different.')}#account",
                                        status_code=303)
            try:
                auth.set_password(c, sess.user_id, password)  # also signs out every session
            except auth.AuthError as e:
                return RedirectResponse(f"/setup?error={_q(str(e))}#account", status_code=303)
            auth.event(c, "password_changed", sess.username, ctx.ip(request))
        finally:
            c.close()
        return _signed_in_redirect(ctx, request, sess.user_id, "/setup?saved=password#account")

    @r.post("/account/username")
    def account_username(request: Request, username: Annotated[str, Form(max_length=64)] = ""):
        sess = request.state.session
        c = ctx.conn()
        try:
            try:
                auth.rename_admin(c, sess.user_id, username)
            except auth.AuthError as e:
                return RedirectResponse(f"/setup?error={_q(str(e))}#account", status_code=303)
            auth.event(c, "username_changed", username.strip(), ctx.ip(request), f"was {sess.username}")
        finally:
            c.close()
        return RedirectResponse("/setup?saved=account#account", status_code=303)

    @r.post("/account/signout-all")
    def account_signout_all(request: Request):
        c = ctx.conn()
        try:
            n = auth.end_all_sessions(c)
            auth.event(c, "signout_all", request.state.session.username, ctx.ip(request), f"{n} sessions ended")
        finally:
            c.close()
        resp = RedirectResponse("/login", status_code=303)
        resp.delete_cookie(auth.COOKIE, path="/")
        return resp

    @r.post("/setup/access")
    def setup_access(public_view: str = Form(""), allowed_hosts: Annotated[str, Form(max_length=4000)] = ""):
        hosts = [h.strip().lower() for h in _lines(allowed_hosts.replace(",", "\n"))]
        c = ctx.conn()
        try:
            db.set_settings(c, {"public_view": bool(public_view), "allowed_hosts": hosts})
        finally:
            c.close()
        return RedirectResponse("/setup?saved=access#access", status_code=303)

    @r.get("/partials/jobbar", response_class=HTMLResponse)
    def jobbar_partial(request: Request):
        return ctx.templates.TemplateResponse(request, "_jobbar.html", {})

    @r.get("/partials/resources", response_class=HTMLResponse)
    def resources_partial(request: Request):
        """The header's resource monitor, polled every few seconds by every open page.
        Rendered without the page context, whose job bar and notices read the
        index: this answer comes from /proc and the cgroup only, so it stays quick
        while a scan holds the database."""
        html = ctx.templates.env.get_template("_resources_oob.html").render(r=request.app.state.monitor.reading())
        return HTMLResponse(html)

    @r.get("/partials/status", response_class=HTMLResponse)
    def status_partial(request: Request):
        c = ctx.conn()
        try:
            return ctx.templates.TemplateResponse(request, "_status.html",
                                                  {**ctx.job_view(c), "settings": db.get_settings(c)})
        finally:
            c.close()

    @r.get("/api/status")
    def api_status():
        c = ctx.conn()
        try:
            v = ctx.job_view(c)
            snap, stats = ctx.live_stats(c)
            return JSONResponse({"version": __version__, "build": build_label(), "stats": stats, "fresh": snap.fresh,
                                 "active": v["active"], "live": v["live"], "paused": v["paused"]})
        finally:
            c.close()

    @r.get("/healthz")
    def healthz():
        return {"ok": True}

    return r
