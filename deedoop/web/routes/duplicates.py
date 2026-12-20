"""Duplicate groups, file detail, duplicate exports, and mark controls."""

from __future__ import annotations

import datetime as dt
from typing import Annotated

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response, StreamingResponse

from ... import changes, db, queries, scanners, totals
from ...categories import CATEGORIES
from ..context import AppContext, MinMb, Page, _q_params, _with_msg, threshold_of


def router(ctx: AppContext) -> APIRouter:
    r = APIRouter()

    @r.get("/duplicates", response_class=HTMLResponse)
    def duplicates(request: Request, method: str = "exact", category: str = "", q: str = "", min_mb: MinMb = 0,
                   disk: str = "", group: int = 0, archives: str = "", page: Page = 1, msg: str = "", error: str = ""):
        method = method if method in queries.METHODS else "exact"
        flt = queries.GroupFilter(method=method, category=category, q=q, min_size=int(min_mb * 1e6), disk=disk,
                                  group=group, archives=bool(archives), page=page)
        c = ctx.conn()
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
            disks = [row[0] for row in c.execute("SELECT DISTINCT disk FROM roots WHERE enabled = 1 ORDER BY disk")]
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
            return ctx.render(request, "duplicates.html", groups=groups,
                              totals_at=msnap, members=members, total=total, capped=capped,
                              total_text=f"{total:,}+" if capped else f"{total:,}",
                              wasted=wasted, flt=flt, pages=pages, categories=CATEGORIES, disks=disks, qs=qs,
                              min_mb=min_mb or "", methods={m: queries.METHODS[m] for m in shown}, counts=counts,
                              method_on=method in scanners.methods(settings), media_fields=queries.MEDIA_FIELDS,
                              settings=settings, marked=changes.marked_in_groups(c, [g["id"] for g in groups]),
                              marks=changes.marks_summary(c), keeper_rules=changes.KEEPER_RULES, msg=msg, error=error,
                              back=str(request.url.path) + ("?" + str(request.url.query) if request.url.query else ""))
        finally:
            flt.clear_match(c)
            c.close()

    @r.get("/file/{file_id}", response_class=HTMLResponse)
    def file_page(request: Request, file_id: int):
        c = ctx.conn()
        try:
            f = queries.file_detail(c, file_id)
            if f is None:
                return Response("No such file in the index", status_code=404)
            s = db.get_settings(c)
            return ctx.render(request, "file.html", f=f,
                              similar=queries.similar_for_file(c, file_id, threshold_of(s))
                              if s["similar_matching"] else [])
        finally:
            c.close()

    @r.get("/export/duplicates.{fmt}")
    def export(fmt: str, method: str = "exact", category: str = "", q: str = "", min_mb: MinMb = 0, disk: str = "",
               archives: str = ""):
        flt = queries.GroupFilter(method=method, category=category, q=q, min_size=int(min_mb * 1e6), disk=disk,
                                  archives=bool(archives))
        if fmt not in ("csv", "json"):
            return Response(status_code=404)

        def gen():
            c = ctx.conn()
            try:
                yield from (queries.export_csv(c, flt) if fmt == "csv" else queries.export_json(c, flt))
            finally:
                flt.clear_match(c)
                c.close()

        stamp = dt.datetime.now().strftime("%Y%m%d-%H%M")
        media = "text/csv" if fmt == "csv" else "application/json"
        return StreamingResponse(gen(), media_type=media, headers={
            "Content-Disposition": f'attachment; filename="deedoop-duplicates-{stamp}.{fmt}"'})

    @r.post("/marks/group")
    def marks_group(group_id: int = Form(...), keep: int = Form(...), back: str = Form("")):
        c = ctx.conn()
        try:
            n = changes.mark_group(c, group_id, keep)
        finally:
            c.close()
        return RedirectResponse(_with_msg(ctx.back(back), f"{n} marked for removal"), status_code=303)

    @r.post("/marks/group/{group_id}/all")
    def marks_group_all(group_id: int, files: Annotated[str, Form(max_length=200_000, pattern=r"^[0-9,]*$")],
                        back: str = Form("")):
        shown = {int(x) for x in files.split(",") if x}  # SC7: digits and commas only, bounded
        c = ctx.conn()
        try:
            n = changes.mark_group_all(c, group_id, shown)
        except changes.GroupChanged as e:
            return RedirectResponse(_with_msg(ctx.back(back), str(e), "error"), status_code=303)
        finally:
            c.close()
        return RedirectResponse(_with_msg(ctx.back(back), f"{n} marked for removal; no copy will be kept"), status_code=303)

    @r.post("/marks/group/{group_id}/clear")
    def marks_group_clear(group_id: int, back: str = Form("")):
        c = ctx.conn()
        try:
            changes.unmark_group(c, group_id)
        finally:
            c.close()
        return RedirectResponse(_with_msg(ctx.back(back), "Marks cleared for this group"), status_code=303)

    @r.post("/marks/bulk")
    def marks_bulk(method: str = Form("exact"), category: str = Form(""), q: str = Form(""),
                   min_mb: Annotated[float, Form(ge=0, le=1e9)] = 0,
                   disk: str = Form(""), rule: str = Form("suggested"), text: str = Form(""), back: str = Form("")):
        if rule not in changes.KEEPER_RULES or method == "similar":
            return RedirectResponse(ctx.back(back), status_code=303)
        flt = queries.GroupFilter(method=method, category=category, q=q, min_size=int(min_mb * 1e6), disk=disk,
                                  per_page=10**9)
        c = ctx.conn()
        try:
            groups, _total, _wasted = queries.list_groups(c, flt)
            res = changes.mark_groups(c, [g["id"] for g in groups], rule, text.strip())
        finally:
            c.close()
        msg = f"{res['files']:,} copies in {res['groups']:,} groups marked for removal"
        if res["left"]:
            msg += f"; {res['left']:,} groups left alone (no copy matched the rule)"
        return RedirectResponse(_with_msg(ctx.back(back), msg), status_code=303)

    @r.post("/marks/reviewed")
    def marks_reviewed():
        c = ctx.conn()
        try:
            s = db.get_settings(c)
            n = changes.mark_reviewed(c, threshold_of(s), s)
        finally:
            c.close()
        return RedirectResponse(_with_msg("/changes", f"{n} copies from Review marked for removal"), status_code=303)

    @r.post("/marks/clear")
    def marks_clear(file_id: Annotated[list[int] | None, Form()] = None, everything: str = Form("")):
        c = ctx.conn()
        try:
            changes.clear_marks(c, None if everything else (file_id or []))
        finally:
            c.close()
        return RedirectResponse(_with_msg("/changes", "All marks cleared" if everything else "Kept: no longer marked"),
                                status_code=303)

    return r
