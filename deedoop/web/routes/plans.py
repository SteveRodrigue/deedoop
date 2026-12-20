"""Reorganize preview and saved-plan routes."""

from __future__ import annotations

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response, StreamingResponse

from ... import changes, db, plans, queries
from ... import summaries as summaries_mod
from ...categories import CATEGORIES
from ..context import PLAN_LIMIT, AppContext, Page, _q, _q_params
from ..security import safe_next


def _plan_inputs(c, loc, dir, q, kind, year, camera, no_gps, no_date, dups):
    locs = queries.locations(c)
    if not loc and locs:
        loc = locs[0]["key"]
    flt = queries.BrowseFilter(loc=loc, dir=dir.strip("/"), q=q, kind=kind, year=year, camera=camera,
                               no_gps=bool(no_gps), no_date=bool(no_date), dups=bool(dups))
    source = {"loc": loc, "dir": flt.dir, "q": q, "kind": kind, "year": year, "camera": camera,
              "no_gps": no_gps, "no_date": no_date, "dups": dups}
    return locs, flt, source


def _run_preview(ctx: AppContext, c, flt, rule):
    rows = queries.selection(c, flt, limit=PLAN_LIMIT + 1)
    capped = len(rows) > PLAN_LIMIT
    return plans.preview(c, ctx.cfg.mnt, rows[:PLAN_LIMIT], rule), capped


def router(ctx: AppContext) -> APIRouter:
    r = APIRouter()

    # Browse was removed in 0.43 (2026-12-08): Unraid's file manager lists
    # folders; deedoop keeps what only its index can do (Duplicates, Review,
    # Organize). Old /browse links go to Organize.
    @r.get("/browse")
    def browse_gone():
        return RedirectResponse("/reorganize", status_code=301)

    @r.get("/reorganize", response_class=HTMLResponse)
    def reorganize(request: Request, loc: str = "", dir: str = "", q: str = "", kind: str = "", year: str = "",
                   camera: str = "", no_gps: str = "", no_date: str = "", dups: str = "", template: str = "",
                   fallback: str = "undated", conflicts: str = "rename", status: str = "", page: Page = 1):
        c = ctx.conn()
        try:
            locs, flt, source = _plan_inputs(c, loc, dir, q, kind, year, camera, no_gps, no_date, dups)
            rule = plans.Rule(template.strip() or plans.DEFAULT_TEMPLATE, fallback, conflicts)

            def build(c2) -> dict:
                try:
                    items, capped = _run_preview(ctx, c2, flt, rule)
                    return {"items": items, "capped": capped, "error": ""}
                except plans.RuleError as e:
                    return {"items": [], "capped": False, "error": str(e)}

            # Up to 50,000 files: built in the background (kept in memory for the
            # pages and status tabs of the same preview), the form shows at once.
            key = "preview:" + _q_params(**source, template=rule.template, fallback=fallback, conflicts=conflicts)
            preview = ctx.summaries.get(c, key, build, persist=False) if locs else summaries_mod.Snap(
                key, None, 0.0, True)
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
        return ctx.render(request, "reorganize.html", locs=locs, flt=flt, source=source, rule=rule, error=error,
                          preview=preview, heavy=([preview], ["plan-preview"]),
                          summ=summ, shown=shown[(page - 1) * per_page:page * per_page], total_shown=len(shown),
                          status=status, page=page, pages=pages, capped=capped, limit=PLAN_LIMIT, base=base,
                          statuses=plans.STATUS, presets=plans.PRESETS, tokens=plans.TOKENS,
                          fallbacks=plans.FALLBACKS, conflict_opts=plans.CONFLICTS, src_qs=src_qs, rule_qs=rule_qs,
                          categories=CATEGORIES)

    @r.post("/reorganize/save")
    def reorganize_save(loc: str = Form(""), dir: str = Form(""), q: str = Form(""), kind: str = Form(""),
                        year: str = Form(""), camera: str = Form(""), no_gps: str = Form(""),
                        no_date: str = Form(""), dups: str = Form(""), template: str = Form(...),
                        fallback: str = Form("undated"), conflicts: str = Form("rename"), name: str = Form("")):
        c = ctx.conn()
        try:
            _locs, flt, source = _plan_inputs(c, loc, dir, q, kind, year, camera, no_gps, no_date, dups)
            rule = plans.Rule(template.strip(), fallback, conflicts)
            try:
                items, _capped = _run_preview(ctx, c, flt, rule)
            except plans.RuleError:
                return RedirectResponse("/reorganize?" + _q_params(**source, template=template), status_code=303)
            pid = plans.save(c, name or rule.template, rule, source, items)
        finally:
            c.close()
        return RedirectResponse(f"/plans/{pid}?saved=1", status_code=303)

    @r.get("/plans", response_class=HTMLResponse)
    def plans_page(request: Request):
        c = ctx.conn()
        try:
            return ctx.render(request, "plans.html", plans=plans.list_plans(c), statuses=plans.STATUS)
        finally:
            c.close()

    @r.get("/plans/{plan_id}", response_class=HTMLResponse)
    def plan_page(request: Request, plan_id: int, status: str = "", page: Page = 1, saved: str = "",
                  checked: str = "", error: str = ""):
        c = ctx.conn()
        try:
            p = plans.get_plan(c, plan_id)
            if p is None:
                return Response("No such plan", status_code=404)
            per_page = 200
            items, total = plans.plan_items(c, plan_id, status, page, per_page)
            folders = plans.plan_folders(c, plan_id)
            gate = ctx.gate_view(c)
            applied = c.execute("SELECT id, state, created_at FROM actions WHERE plan_id = ? ORDER BY id DESC",
                                (plan_id,)).fetchall()
        finally:
            c.close()
        pages = max(1, -(-total // per_page))
        return ctx.render(request, "plan.html", p=p, items=items, total=total, status=status, page=page, pages=pages,
                          statuses=plans.STATUS, folders=folders, saved=saved, checked=checked, error=error,
                          gate=gate, applied=applied,
                          src_qs=_q_params(**p["source"], template=p["rule"]["template"],
                                           fallback=p["rule"]["fallback"], conflicts=p["rule"]["conflicts"]))

    @r.post("/plans/{plan_id}/recheck")
    def plan_recheck(plan_id: int):
        c = ctx.conn()
        try:
            res = plans.recheck(c, plan_id)
        finally:
            c.close()
        # Fixed local page; safe_next makes that plain to static analysis (SC7).
        return RedirectResponse(safe_next(f"/plans/{int(plan_id)}?checked={int(res['stale'])}", "/plans"),
                                status_code=303)

    @r.post("/plans/{plan_id}/delete")
    def plan_delete(plan_id: int):
        c = ctx.conn()
        try:
            with db.Tx(c):
                c.execute("DELETE FROM plans WHERE id = ?", (plan_id,))
        finally:
            c.close()
        return RedirectResponse("/plans", status_code=303)

    @r.get("/plans/{plan_id}/export.csv")
    def plan_export(plan_id: int):
        c = ctx.conn()
        try:
            if plans.get_plan(c, plan_id) is None:
                return Response(status_code=404)
        finally:
            c.close()

        def gen():
            c2 = ctx.conn()
            try:
                yield from plans.export_csv(c2, plan_id)
            finally:
                c2.close()

        return StreamingResponse(gen(), media_type="text/csv", headers={
            "Content-Disposition": f'attachment; filename="deedoop-plan-{plan_id}.csv"'})

    @r.post("/plans/{plan_id}/apply")
    def plan_apply(request: Request, plan_id: int, confirm: str = Form("")):
        # Fixed local page; safe_next makes that plain to static analysis (SC7).
        page = safe_next(f"/plans/{int(plan_id)}", "/plans")
        if not confirm:
            return RedirectResponse(safe_next(f"{page}?error=" + _q("Tick the box to confirm"), "/plans"),
                                    status_code=303)
        c = ctx.conn()
        try:
            aid = changes.create_move(c, ctx.cfg.mnt, plan_id)
            ctx.who(request, c, aid)
        except changes.ChangeError as e:
            return RedirectResponse(safe_next(f"{page}?error=" + _q(str(e)), "/plans"), status_code=303)
        finally:
            c.close()
        ctx.worker.wake()
        return RedirectResponse(safe_next(f"/changes/{int(aid)}", "/changes"), status_code=303)

    return r
