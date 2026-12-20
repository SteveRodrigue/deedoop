"""Changes queue, removal creation, undo, selective restore, and quarantine purge."""

from __future__ import annotations

import json
from typing import Annotated

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from starlette.concurrency import run_in_threadpool

from ... import auth, changes
from ...worker import JOB_NAMES as worker_job_names
from ..context import AppContext, Page, _with_msg, preview_marks_limit
from ..security import safe_next


def _undo_queued_msg(c, what: str) -> str:
    """Jobs run one at a time: say so when the Undo waits for another."""
    busy = c.execute("SELECT id, type FROM jobs WHERE state = 'running' ORDER BY id LIMIT 1").fetchone()
    if busy is None:
        return f"{what} started"
    return f"{what} queued: it starts when {worker_job_names.get(busy['type'], busy['type'])} #{busy['id']} finishes"


def _restore(ctx: AppContext, action_id: int, seqs: list[int]):
    page = safe_next(f"/changes/{int(action_id)}", "/changes")
    c = ctx.conn()
    try:
        jid = changes.request_undo(c, ctx.cfg.mnt, action_id, seqs)
        n = len(json.loads(c.execute("SELECT params FROM jobs WHERE id = ?", (jid,)).fetchone()[0])["seqs"])
        msg = _undo_queued_msg(c, f"Restore of {n:,} file{'s' if n != 1 else ''}")
    except changes.ChangeError as e:
        return RedirectResponse(_with_msg(page, str(e), "error"), status_code=303)
    finally:
        c.close()
    ctx.worker.wake()
    return RedirectResponse(_with_msg(page, msg), status_code=303)


def router(ctx: AppContext) -> APIRouter:
    r = APIRouter()

    @r.get("/changes", response_class=HTMLResponse)
    def changes_page(request: Request, page: Page = 1, msg: str = "", error: str = ""):
        per_page = 200
        c = ctx.conn()
        try:
            summ = changes.marks_summary(c)  # the marks table alone: quick, always true
            gate = ctx.gate_view(c)
            # Which marked copies sit outside the writable folders, shown before
            # anything starts (SC2); only while changes are possible at all.
            where = gate["where"] if gate["open"] else None
            rows = changes.marked(c, per_page, (max(page, 1) - 1) * per_page, where)
            # What a removal would skip looks at the folders of the marks on disk
            # (issue #79). Worked out here, from the marks (a few thousand rows
            # and their folders, once each); past PREVIEW_MARKS the removal
            # itself skips and lists them. Nothing counts in the background.
            check = where is not None and 0 < summ["files"]
            preview = changes.removal_preview(c, ctx.cfg.mnt) if check and summ["files"] <= preview_marks_limit() else None
            return ctx.render(request, "changes.html", gate=gate, summ=summ, rows=rows, preview=preview,
                              too_many_to_check=check and preview is None,
                              page=page, pages=max(1, -(-summ["files"] // per_page)),
                              reviewed=ctx.reviewed_removals(c),
                              actions=changes.list_actions(c), modes=changes.MODES, msg=msg, error=error,
                              **ctx.job_view(c))
        finally:
            c.close()

    @r.post("/changes/remove")
    def changes_remove(request: Request, mode: str = Form("quarantine"), confirm: str = Form(""),
                       password: Annotated[str, Form(max_length=auth.MAX_PASSWORD)] = ""):
        if mode == "delete" and confirm.strip().lower() != "delete":
            return RedirectResponse(_with_msg("/changes", "Type DELETE to confirm a permanent delete", "error"),
                                    status_code=303)
        c = ctx.conn()
        try:
            if mode == "delete" and (err := ctx.confirm(request, c, password)):
                return RedirectResponse(_with_msg("/changes", err, "error"), status_code=303)
            aid = changes.create_removal(c, ctx.cfg.mnt, mode)
            ctx.who(request, c, aid)
        except changes.ChangeError as e:
            return RedirectResponse(_with_msg("/changes", str(e), "error"), status_code=303)
        finally:
            c.close()
        ctx.worker.wake()
        return RedirectResponse(f"/changes/{aid}", status_code=303)

    @r.get("/changes/{action_id}", response_class=HTMLResponse)
    def change_page(request: Request, action_id: int, status: str = "", page: Page = 1, msg: str = "",
                    error: str = ""):
        c = ctx.conn()
        try:
            a = changes.get_action(c, action_id)
            if a is None:
                return Response("No such change", status_code=404)
            per_page = 200
            items, total, counts = changes.action_items(c, action_id, status, page, per_page)
            view = ctx.job_view(c)
            act = view["active"]
            # Jobs run one at a time: name the job another one of this change waits for.
            waits_for = (f"{worker_job_names.get(act['type'], act['type'])} #{act['id']}"
                         if act and json.loads(act["params"] or "{}").get("action_id") != action_id else "")
            return ctx.render(request, "change.html", a=a, waits_for=waits_for, items=items, total=total,
                              counts=counts, status=status, page=page, pages=max(1, -(-total // per_page)),
                              statuses=changes.ITEM_STATUS, modes=changes.MODES, gate=ctx.gate_view(c),
                              msg=msg, error=error, **view)
        finally:
            c.close()

    @r.post("/changes/{action_id}/undo")
    def change_undo(action_id: int, back: str = Form("")):
        # back=history: the Undo button on a History row returns to the list.
        # Only two fixed pages; safe_next makes that plain to static analysis (SC7).
        page = safe_next("/changes#history" if back == "history" else f"/changes/{action_id}", "/changes")
        c = ctx.conn()
        try:
            changes.request_undo(c, ctx.cfg.mnt, action_id)
            msg = _undo_queued_msg(c, "Undo")
        except changes.ChangeError as e:
            return RedirectResponse(_with_msg(page, str(e), "error"), status_code=303)
        finally:
            c.close()
        ctx.worker.wake()
        return RedirectResponse(_with_msg(page, msg), status_code=303)

    @r.post("/changes/{action_id}/restore")
    async def change_restore(request: Request, action_id: int):
        # "Restore selected": put back only the ticked files of a change. The
        # form names at most one page of seq numbers (changes.MAX_RESTORE).
        form = await request.form()
        try:
            seqs = [int(v) for v in form.getlist("seq")[: changes.MAX_RESTORE + 1]]
        except (TypeError, ValueError):
            seqs = []
        return await run_in_threadpool(_restore, ctx, action_id, seqs)

    @r.post("/changes/{action_id}/purge")
    def change_purge(request: Request, action_id: int, confirm: str = Form(""),
                     password: Annotated[str, Form(max_length=auth.MAX_PASSWORD)] = ""):
        # Fixed local page; safe_next makes that plain to static analysis (SC7).
        page = safe_next(f"/changes/{int(action_id)}", "/changes")
        if not confirm:
            return RedirectResponse(_with_msg(page, "Tick the box to confirm", "error"), status_code=303)
        c = ctx.conn()
        try:
            if err := ctx.confirm(request, c, password):
                return RedirectResponse(_with_msg(page, err, "error"), status_code=303)
            changes.request_purge(c, ctx.cfg.mnt, action_id)
        except changes.ChangeError as e:
            return RedirectResponse(_with_msg(page, str(e), "error"), status_code=303)
        finally:
            c.close()
        ctx.worker.wake()
        return RedirectResponse(_with_msg(page, "Emptying the quarantine"), status_code=303)

    return r
