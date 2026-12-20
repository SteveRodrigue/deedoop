"""Archive coverage views and covered-archive removal routes."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from ... import auth, backups, changes, db, queries, scanners
from ...archive_index import LEVELS, level_of
from ..context import AppContext, Page, _q_params, _with_msg, threshold_of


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


def router(ctx: AppContext) -> APIRouter:
    r = APIRouter()

    @r.get("/archives", response_class=HTMLResponse)
    def archives_page(request: Request):
        c = ctx.conn()
        try:
            return ctx.render(request, "archives.html", archives=queries.archive_list(c), settings=db.get_settings(c),
                              backup_sets=backups.set_list(c))
        finally:
            c.close()

    @r.get("/archives/remove", response_class=HTMLResponse)
    def archives_remove_page(request: Request, level: str = "", id: int = 0, error: str = ""):
        """Confirm removing archives that are already fully on disk: the ones the
        saved counts show (changes.covered_archives), checked in full just before
        each is removed."""
        c = ctx.conn()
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
            # Saved counts only (live=False): the removal job checks every photo,
            # and every part of a Takeout before the first goes.
            rows = changes.covered_archives(c, level, t, ids, live=False)
            if level == "similar" or t is None:
                more_similar = 0
            elif ids:
                more_similar = len(_archive_sets(
                    [row for row in changes.covered_archives(c, "similar", t, ids, live=False) if row["level"] != "exact"]))
            else:
                # The count the Archives tab shows: the similar photos of each are
                # checked against Review on the other level's page, not here.
                more_similar = sum(1 for e in queries.archive_list(c) if e["level"] == "similar")
            sets = _archive_sets(rows)
            return ctx.render(request, "archive_remove.html", sets=sets, level=level, levels=LEVELS, one=id,
                              similar_on=t is not None, more_similar=more_similar,
                              total=sum(e["size"] for e in sets), gate=ctx.gate_view(c), modes=changes.MODES,
                              error=error, **ctx.job_view(c))
        finally:
            c.close()

    @r.post("/archives/remove")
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
        c = ctx.conn()
        try:
            if mode == "delete" and (err := ctx.confirm(request, c, password)):
                return RedirectResponse(_with_msg(back, err, "error"), status_code=303)
            aid = changes.create_archive_removal(c, ctx.cfg.mnt, mode, level, _archive_threshold(db.get_settings(c)),
                                                 file_id)
            ctx.who(request, c, aid)
        except changes.ChangeError as e:
            return RedirectResponse(_with_msg(back, str(e), "error"), status_code=303)
        finally:
            c.close()
        ctx.worker.wake()
        return RedirectResponse(f"/changes/{aid}", status_code=303)

    @r.get("/archives/{file_id}", response_class=HTMLResponse)
    def archive_page(request: Request, file_id: int, status: str = "new", album: str = "", page: Page = 1):
        status = status if status in queries.STATUSES or status == "all" else "new"
        per_page = 120
        c = ctx.conn()
        try:
            parts = queries.archive_parts(c, file_id)
            if not parts:
                return Response("No such archive in the index", status_code=404)
            s = db.get_settings(c)
            threshold = threshold_of(s) if s["similar_matching"] else None
            counts, albums, new_bytes = queries.archive_summary(c, parts, threshold)
            if album:
                row = next((a for a in albums if a["name"] == album), None)
                total_shown = (row["members"] if status == "all"
                               else (row["new"] + row["unreadable"]) if status == "new"
                               else row[status]) if row else 0
            else:
                total_shown = (sum(counts.values()) if status == "all"
                               else (counts["new"] + counts["unreadable"]) if status == "new"
                               else counts[status])
            pages = max(1, -(-total_shown // per_page))
            page = min(max(page, 1), pages)
            shown = queries.archive_members(
                c, parts, threshold, limit=per_page, offset=(page - 1) * per_page,
                status=status, album=album,
            )
        finally:
            c.close()
        first = parts[0]
        label = queries._set_label(first) if first["takeout_set"] else first["name"]
        n = sum(counts.values())
        on_disk = counts["exact"] + counts["image"] + counts["similar"]
        level = level_of(counts, n, sum(1 for p in parts if p["error"]))
        return ctx.render(request, "archive.html", parts=parts, level=level,
                          exact_pct=100 * counts["exact"] // n if n else 0, any_pct=100 * on_disk // n if n else 0,
                          label=label, albums=albums, shown=shown, total_shown=total_shown, status=status,
                          album=album, counts=counts, statuses=queries.STATUSES, page=page, pages=pages,
                          file_id=file_id, total=n, new_bytes=new_bytes,
                          qs=_q_params(status=status if status != "new" else "", album=album))

    return r
