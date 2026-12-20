"""Similar-photo and similar-media Review queue routes."""

from __future__ import annotations

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from ... import av, db, media_similar, queries, review_sort, scanners, similar, totals
from ..context import AppContext, _with_msg, threshold_of


def router(ctx: AppContext) -> APIRouter:
    r = APIRouter()

    @r.get("/review", response_class=HTMLResponse)
    def review(request: Request, view: str = "queue", done: str = "", kind: str = "photos", msg: str = ""):
        c = ctx.conn()
        try:
            s = db.get_settings(c)
            t = threshold_of(s)
            decided = view == "decided"
            # Saved by the jobs and kept up to date by each decision (totals.py);
            # at another closeness they are "–" until the recount job ends.
            rc = ctx.review_totals(c, t)
            photo_counts, media_counts = rc.get("photos"), rc.get("media")
            if kind == "media":
                sort = review_sort.valid(s.get("review_media_sort"))
                pairs = [p for p in (queries.media_pair_view(c, row) for row in media_similar.queue(
                    c, decided=decided, limit=100 if decided else 2, sort=sort)) if p]
                for p in pairs:
                    for side in (p["a"], p["b"]):
                        side["play"] = av.plays_in_browser(side["ext"], side["vcodec"])
                return ctx.render(request, "review_media.html", pairs=pairs, view="decided" if decided else "queue",
                                  counts=media_counts, photo_counts=photo_counts, settings=s,
                                  decisions=media_similar.DECISIONS, done=done, msg=msg, sort=sort,
                                  sorts=review_sort.SORTS, media_on="media_similar" in scanners.methods(s))
            sort = review_sort.valid(s.get("review_sort"))
            pairs = [p for p in (queries.pair_view(c, row) for row in similar.queue(
                c, t, decided=decided, limit=100 if decided else 2, sort=sort)) if p]
            return ctx.render(request, "review.html", pairs=pairs, view="decided" if decided else "queue",
                              sort=sort, sorts=review_sort.SORTS,
                              counts=photo_counts, threshold=t, settings=s, decisions=similar.DECISIONS,
                              done=done, msg=msg, max_distance=similar.MAX_DISTANCE, media_counts=media_counts)
        finally:
            c.close()

    @r.post("/review/sort")
    def review_sort_set(sort: str = Form(...), kind: str = Form("photos")):
        """Remember the order of the Review queue for this kind (a setting, so it
        stays until changed). SC7: only names from our own lists are stored or
        put in the redirect."""
        media = kind == "media"
        chosen = review_sort.valid(sort)
        c = ctx.conn()
        try:
            db.set_settings(c, {"review_media_sort" if media else "review_sort": chosen})
        finally:
            c.close()
        return RedirectResponse(_with_msg("/review?kind=media" if media else "/review",
                                          f"Sorted: {review_sort.SORTS[chosen]}"), status_code=303)

    @r.post("/review/media/decide")
    def review_media_decide(a: int = Form(...), b: int = Form(...), decision: str = Form(...)):
        c = ctx.conn()
        try:
            # The click saves the decision and the Review counts, nothing more
            # (see review_decide).
            with totals.review_change(c, "media_similar", media_similar.pair_key(c, a, b)):
                ok = media_similar.decide(c, a, b, decision)
        finally:
            c.close()
        # SC7: the redirect carries only a name from our own list, never the posted text.
        done = next((d for d in media_similar.DECISIONS if d == decision), "") if ok else ""
        return RedirectResponse(f"/review?kind=media&done={done}", status_code=303)

    @r.post("/review/media/undo")
    def review_media_undo(a: int = Form(...), b: int = Form(...)):
        c = ctx.conn()
        try:
            with totals.review_change(c, "media_similar", media_similar.pair_key(c, a, b)):
                media_similar.undo(c, a, b)
        finally:
            c.close()
        return RedirectResponse(_with_msg("/review?kind=media&view=decided", "Decision undone"), status_code=303)

    @r.post("/review/decide")
    def review_decide(a: int = Form(...), b: int = Form(...), decision: str = Form(...)):
        c = ctx.conn()
        try:
            t = threshold_of(db.get_settings(c))
            # The click saves the decision and the Review counts (which read only
            # the copies of these two photos), nothing more. It used to rebuild
            # the similar groups around the pair too: similar photos chain into
            # big sets, and that walk took minutes per click on a cold 2M-file
            # index on an array disk (2026-12-08). The groups on the
            # Duplicates tab only show suggestions; they follow the decisions
            # when the next scan or change rebuilds them. Marks and removals read
            # the decisions themselves (changes.review_removals).
            with totals.review_change(c, "similar", similar.pair_key(c, a, b), t):
                ok = similar.decide(c, a, b, decision)
        finally:
            c.close()
        # SC7: the redirect carries only a name from our own list, never the posted text.
        done = next((d for d in similar.DECISIONS if d == decision), "") if ok else ""
        return RedirectResponse(f"/review?done={done}", status_code=303)

    @r.post("/review/undo")
    def review_undo(a: int = Form(...), b: int = Form(...)):
        c = ctx.conn()
        try:
            t = threshold_of(db.get_settings(c))
            with totals.review_change(c, "similar", similar.pair_key(c, a, b), t):
                similar.undo(c, a, b)
        finally:
            c.close()
        return RedirectResponse(_with_msg("/review?view=decided", "Decision undone"), status_code=303)

    @r.post("/review/threshold")
    def review_threshold(threshold: int = Form(...), view: str = Form("queue")):
        c = ctx.conn()
        try:
            t = max(0, min(threshold, similar.MAX_DISTANCE))
            db.set_settings(c, {"similar_threshold": t})
            # Other pairs are in or out at this closeness: the similar groups, the
            # archives' coverage and the Review counts are worked out by a job,
            # never in this request (minutes cold on a big index), and only those.
            if not c.execute("SELECT 1 FROM jobs WHERE type = 'regroup' AND state = 'queued' "
                             "AND params LIKE '%\"similar\"%'").fetchone():
                db.enqueue_job(c, "regroup", {"similar": True})
        finally:
            c.close()
        ctx.worker.wake()
        return RedirectResponse(_with_msg(f"/review?view={'decided' if view == 'decided' else 'queue'}",
                                          f"Match closeness set to {t}. The groups are being rebuilt in the background."),
                                status_code=303)

    return r
