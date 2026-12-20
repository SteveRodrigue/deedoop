"""Dashboard, Setup, scan controls, restart notices, same-path check, and scan log."""

from __future__ import annotations

import datetime as dt
import json
import time
from typing import Annotated, Any

from fastapi import APIRouter, Form, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from starlette.concurrency import run_in_threadpool

from ... import (
    applog,
    auth,
    av,
    benchmark,
    changes,
    config,
    db,
    heartbeat,
    indexpace,
    pace,
    restarts,
    scanners,
    similar,
    totals,
)
from ...discovery import RootError, add_custom_root, list_disks, list_shares, remove_root, sync_share_roots
from ...engine import slots as engine_slots
from ...metadata import exiftool_available
from ...tls import RENEW_DAYS, TlsInfo
from ...worker import JOB_NAMES as worker_job_names
from ..context import APP_LOG, LOG_PAGE_LINES, AppContext, _lines, _q

DASHBOARD_NOTICES = {
    "noshares": ("err", "There is nothing to scan yet: tick the shares to scan on the Setup screen and save, "
                        "then start the scan."),
    "queued": ("ok", "Scan queued: it starts as soon as the job that is running now finishes."),
}


def router(ctx: AppContext) -> APIRouter:
    r = APIRouter()

    @r.get("/guide/array", response_class=HTMLResponse)
    def guide_array(request: Request):
        """What an index on an array disk means, and what to change (read-only)."""
        c = ctx.conn()
        try:
            settings = db.get_settings(c)
            place = pace.index_place(ctx.cfg.config_dir, ctx.cfg.mnt)
            n_disks = len({row["disk"] for row in c.execute("SELECT disk FROM roots WHERE enabled = 1")}) or 1
            return ctx.render(request, "guide_array.html", place=place, settings=settings,
                              checks=pace.array_checklist(place, settings, ctx.cfg.thumbs_dir, ctx.cfg.config_dir,
                                                          engine_slots(settings, n_disks)), **ctx.job_view(c))
        finally:
            c.close()

    @r.get("/", response_class=HTMLResponse)
    def dashboard(request: Request, notice: Annotated[str, Query(max_length=16)] = ""):
        c = ctx.conn()
        try:
            snap, dsnap = totals.read(c, "dashboard"), totals.read(c, "disks")
            snap, stats = ctx.live_stats(c, snap)
            roots = c.execute("SELECT COUNT(*) FROM roots WHERE enabled = 1").fetchone()[0]
            benchmarked = c.execute("SELECT 1 FROM benchmarks LIMIT 1").fetchone() is not None
            return ctx.render(request, "dashboard.html", stats=stats, roots=roots, benchmarked=benchmarked,
                              numbers=snap, by_cat=(snap.value or {}).get("by_cat", []), disk_snap=dsnap,
                              disks=(dsnap.value or {}).get("disks", []),
                              # saved, moved by each change, Undo and emptying (totals.quarantine_change)
                              quarantine=totals.read(c, "quarantine"),
                              settings=(s := db.get_settings(c)), methods_on=scanners.methods(s),
                              raw_only=scanners.raw_only(s), notice=DASHBOARD_NOTICES.get(notice),
                              index_on_array=pace.index_on_array(ctx.cfg.config_dir, ctx.cfg.mnt), **ctx.job_view(c))
        finally:
            c.close()

    @r.get("/setup", response_class=HTMLResponse)
    def setup(request: Request, error: str = "", saved: str = ""):
        c = ctx.conn()
        try:
            disks = list_disks(ctx.cfg.mnt)
            shares = list_shares(ctx.cfg.mnt, disks)
            settings = db.get_settings(c)
            roots = c.execute("SELECT * FROM roots ORDER BY source, path").fetchall()
            bench_row = c.execute("SELECT * FROM benchmarks ORDER BY id DESC LIMIT 1").fetchone()
            bench = json.loads(bench_row["result"]) if bench_row else None
            applied = settings["bench_applied"]
            dsnap = totals.read(c, "disks")
            counted = dsnap.value or {}
            disk_files = {row["disk"]: row["files"] for row in counted.get("disks", [])}
            gate = ctx.gate_view(c)
            # Per share, the disk paths that hold it: what to add as writable folders.
            share_paths: dict[str, list[dict]] = {}
            for row in roots:
                if row["share"] and row["enabled"]:
                    share_paths.setdefault(row["share"], []).append(
                        {"path": row["path"], "disk": row["disk"], "writable": gate["where"].writable(row["path"])})
            bench_for = benchmark.for_pace(bench["proposal"], settings) if bench else None
            return ctx.render(request, "setup.html", disks=disks, shares=shares, settings=settings, counted=dsnap.ready,
                              share_paths=share_paths,
                              roots=roots, root_counts={k: v for k, v in counted.get("roots", [])}, disk_files=disk_files,
                              totals_at=dsnap,
                              bench=bench, bench_for=bench_for,
                              bench_rows=benchmark.compare(settings, bench_for) if bench_for else [],
                              bench_applied=applied if applied and bench_row and applied.get("bench_id") == bench_row["id"]
                              else None, error=error, saved=saved,
                              mnt=str(ctx.cfg.mnt), exiftool=exiftool_available(), gate=gate, umask=f"{config.umask():03o}",
                              folder_mode=f"{config.folder_mode():o}",
                              scanner_rows=scanners.status(settings), raw_only=scanners.raw_only(settings),
                              takeout_found=counted.get("takeout"),  # saved by the last scan (totals.py), never counted here
                              chromaprint=av.tools_available() and av.chromaprint_available(),
                              tls=ctx.tls_info or TlsInfo(), request_https=ctx.network.is_https(request),
                              renew_days=RENEW_DAYS, index_notes=pace.index_notes(ctx.cfg.config_dir, ctx.cfg.mnt),
                              cpu_note=pace.cpu_share_note(),
                              events=auth.recent_events(c) if request.state.session else [], **ctx.job_view(c))
        finally:
            c.close()

    @r.post("/setup/shares")
    async def setup_shares(request: Request):
        form = await request.form()
        selected = sorted(set(form.getlist("share")))

        def save() -> None:  # in a thread: SQLite may wait for a scan, and the event loop must not
            c = ctx.conn()
            try:
                db.set_settings(c, {"shares": selected})
                sync_share_roots(c, ctx.cfg.mnt)
            finally:
                c.close()

        await run_in_threadpool(save)
        return RedirectResponse("/setup?saved=shares", status_code=303)

    @r.post("/setup/custom")
    def setup_custom(path: str = Form(...)):
        c = ctx.conn()
        try:
            add_custom_root(c, ctx.cfg.mnt, path)
        except RootError as e:
            return RedirectResponse(f"/setup?error={_q(str(e))}", status_code=303)
        finally:
            c.close()
        return RedirectResponse("/setup?saved=folder", status_code=303)

    @r.post("/setup/root/{root_id}/remove")
    def setup_remove_root(root_id: int):
        c = ctx.conn()
        removed = True
        try:
            row = c.execute("SELECT * FROM roots WHERE id = ?", (root_id,)).fetchone()
            if row and row["source"] == "share":
                s = db.get_settings(c)
                db.set_settings(c, {"shares": [x for x in s["shares"] if x != row["share"]]})
            removed = remove_root(c, root_id)
            if not removed:
                with db.Tx(c):
                    if not c.execute(
                        "SELECT 1 FROM jobs WHERE type = 'prune_root' AND state IN ('queued', 'running') "
                        "AND json_extract(params, '$.root_id') = ?",
                        (root_id,),
                    ).fetchone():
                        db.enqueue_job(c, "prune_root", {"root_id": root_id})
        finally:
            c.close()
        if not removed:
            ctx.worker.wake()
        return RedirectResponse("/setup?saved=removed", status_code=303)

    @r.post("/setup/settings")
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
        c = ctx.conn()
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
            indexpace.set_target(after["busy_target_pct"])
            # A method turned off: drop its groups and marks now, without waiting
            # for the next scan, and nothing else. One turned on needs a scan to
            # read files (its settings differ, so the scan looks at every file).
            # Only the archive scanner changes the exact groups themselves
            # (archive members count or not): that one is rebuilt whole.
            off = set(scanners.methods(before)) - set(scanners.methods(after))
            arch_off = scanners.active(before, "archive") and not scanners.active(after, "archive")
            if (off or arch_off) and db.active_job(c) is None and c.execute("SELECT 1 FROM groups LIMIT 1").fetchone():
                db.enqueue_job(c, "regroup", None if arch_off else {"drop": sorted(off)})
        finally:
            c.close()
        ctx.worker.wake()
        return RedirectResponse("/setup?saved=settings#scanners", status_code=303)

    @r.post("/setup/changes")
    def setup_changes(request: Request, allow_changes: str = Form(""), allow_direct_delete: str = Form(""),
                      quarantine_days: int = Form(30), paranoid_checks: str = Form(""),
                      password: Annotated[str, Form(max_length=auth.MAX_PASSWORD)] = ""):
        c = ctx.conn()
        try:
            before = db.get_settings(c)
            opening = (bool(allow_changes) and not before["allow_changes"]) or (
                bool(allow_changes) and bool(allow_direct_delete) and not before["allow_direct_delete"])
            if opening and (err := ctx.confirm(request, c, password)):
                return RedirectResponse(f"/setup?error={_q(err)}#changes", status_code=303)
            db.set_settings(c, {"allow_changes": bool(allow_changes),
                                "allow_direct_delete": bool(allow_changes) and bool(allow_direct_delete),
                                "quarantine_days": max(0, min(quarantine_days, 3650)),
                                "paranoid_checks": bool(paranoid_checks)})
        finally:
            c.close()
        return RedirectResponse("/setup?saved=changes#changes", status_code=303)

    @r.post("/setup/recount")
    def setup_recount():
        """Work out the page totals again, as a job (totals.py): for when they look
        wrong, or files changed outside deedoop. Queued behind any running job."""
        c = ctx.conn()
        try:
            if c.execute("SELECT 1 FROM jobs WHERE type = 'recount' AND state IN ('queued', 'running')").fetchone():
                return RedirectResponse("/setup?saved=recount_queued#totals", status_code=303)
            db.enqueue_job(c, "recount")
        finally:
            c.close()
        ctx.worker.wake()
        return RedirectResponse("/setup?saved=recount_started#totals", status_code=303)

    @r.post("/setup/benchmark")
    def setup_benchmark():
        c = ctx.conn()
        try:
            if (blocker := db.active_job(c)) is not None:
                # It reads the same disks as a scan, so the numbers would be wrong.
                name = f"{worker_job_names.get(blocker['type'], 'Job')} #{blocker['id']}"
                err = f"The benchmark cannot run while {name} is running. Run it when that finishes."
                return RedirectResponse(f"/setup?error={_q(err)}#benchmark", status_code=303)
            if ctx.worker.array.running:
                # A parity check reads every disk too: the benchmark would measure it (parity.py).
                err = (f"Unraid is running a {ctx.worker.array.op.label.lower()}, which reads every disk, so the "
                       "benchmark's numbers would be wrong. Run it when that ends.")
                return RedirectResponse(f"/setup?error={_q(err)}#benchmark", status_code=303)
            db.enqueue_job(c, "benchmark")
        finally:
            c.close()
        ctx.worker.wake()
        return RedirectResponse("/setup?saved=bench_started#benchmark", status_code=303)

    @r.post("/setup/benchmark/apply")
    def setup_benchmark_apply():
        c = ctx.conn()
        try:
            bench = c.execute("SELECT id, result FROM benchmarks ORDER BY id DESC LIMIT 1").fetchone()
            if not bench:
                return RedirectResponse(f"/setup?error={_q('Run the benchmark first.')}#benchmark", status_code=303)
            settings = db.get_settings(c)
            proposal = benchmark.for_pace(json.loads(bench["result"])["proposal"], settings)
            rows = benchmark.compare(settings, proposal)
            db.set_settings(c, {**benchmark.proposal_settings(proposal), "bench_applied": {
                "at": dt.datetime.now().timestamp(), "bench_id": bench["id"],
                "changes": [[row["label"], row["current"], row["proposed"]] for row in rows if row["changed"]]}})
        finally:
            c.close()
        return RedirectResponse("/setup?saved=benchmark#disk-mode", status_code=303)

    @r.post("/setup/benchmark/dismiss")
    def setup_benchmark_dismiss():
        c = ctx.conn()
        try:
            db.set_settings(c, {"bench_hint_dismissed": True})
        finally:
            c.close()
        return RedirectResponse("/", status_code=303)

    @r.get("/same-path", response_class=HTMLResponse)
    def same_path(request: Request):
        c = ctx.conn()
        try:
            snap = totals.read(c, "checks")
            return ctx.render(request, "same_path.html", checks=snap, rows=(snap.value or {}).get("rows", []),
                              errors=(snap.value or {}).get("errors", []), totals_at=snap)
        finally:
            c.close()

    @r.get("/log", response_class=HTMLResponse)
    def scan_log(request: Request, job: Annotated[int, Query(ge=APP_LOG)] = 0,
                 level: Annotated[str, Query(max_length=8)] = "all", partial: bool = False,
                 after: Annotated[int, Query(ge=0)] = 0):
        """The scan log of one job (milestone 7.5); the latest job by default.
        ``job=-1``: what deedoop itself did outside any job (applog.py).
        ``after``: the poll of a running job's log; with no line newer than
        that it answers 204 (htmx keeps the page) after one index lookup,
        instead of reading up to 2,000 lines again (frugal rule, CLAUDE.md)."""
        c = ctx.conn()
        try:
            jobs = c.execute("SELECT id, type, state, started_at, finished_at FROM jobs "
                             "WHERE started_at IS NOT NULL ORDER BY id DESC LIMIT ?", (db.LOG_KEEP_JOBS,)).fetchall()
            level = level if level in db.LOG_LEVELS else "all"
            last_id = 0
            if job == APP_LOG:
                chosen: Any = {"id": APP_LOG, "app": True}
                rows, skipped = applog.lines(db.LOG_LEVELS[level])[-LOG_PAGE_LINES:], 0
            else:
                chosen = next((j for j in jobs if j["id"] == job), jobs[0] if jobs else None)
                last_id = c.execute("SELECT MAX(id) FROM scan_log WHERE job_id = ?",
                                    (chosen["id"],)).fetchone()[0] or 0 if chosen else 0
                if (partial and after and chosen and chosen["state"] in ("queued", "running")
                        and last_id <= after):
                    return Response(status_code=204)  # nothing new: htmx keeps what it shows
                rows, skipped = db.job_log_view(c, chosen["id"], level, LOG_PAGE_LINES) if chosen else ([], 0)
            running = bool(chosen and job != APP_LOG and chosen["state"] in ("queued", "running"))
            log_ctx = {"jobs": jobs, "job": chosen, "rows": rows, "level": level, "skipped": skipped,
                       "head": db.LOG_HEAD, "running": running, "limit": LOG_PAGE_LINES, "last_id": last_id}
            if partial:
                return ctx.templates.TemplateResponse(request, "_log.html", log_ctx)
            return ctx.render(request, "log.html", **log_ctx)
        finally:
            c.close()

    @r.post("/scan/start")
    def scan_start():
        c = ctx.conn()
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
        ctx.worker.wake()
        return RedirectResponse("/?notice=queued" if blocker else "/", status_code=303)

    @r.post("/scan/pause")
    def scan_pause():
        ctx.worker.pause()
        return RedirectResponse("/", status_code=303)

    @r.post("/scan/resume")
    def scan_resume():
        ctx.worker.resume()
        return RedirectResponse("/", status_code=303)

    # A job interrupted by a restart (restarts.py): carry on, or leave it stopped.
    @r.post("/notice/{notice_id}/resume")
    def notice_resume(notice_id: int):
        c = ctx.conn()
        try:
            restarts.resume(c, notice_id)
        finally:
            c.close()
        ctx.worker.wake()
        return RedirectResponse("/", status_code=303)

    @r.post("/notice/{notice_id}/dismiss")
    def notice_dismiss(notice_id: int):
        c = ctx.conn()
        try:
            restarts.dismiss(c, notice_id)
        finally:
            c.close()
        return RedirectResponse("/", status_code=303)

    @r.post("/scan/stop")
    def scan_stop():
        c = ctx.conn()
        try:
            # Cancel queued scans/benchmarks (never silently dropping queued user
            # changes), plus the active job itself if it is still queued (e.g.
            # waiting for an Unraid parity check).
            active = db.active_job(c)
            if active is not None and active["state"] == "queued":
                to_cancel = c.execute(
                    "SELECT id, type, params FROM jobs "
                    "WHERE state = 'queued' AND (id = ? OR type IN ('scan', 'benchmark'))",
                    (active["id"],),
                ).fetchall()
            else:
                to_cancel = c.execute(
                    "SELECT id, type, params FROM jobs WHERE state = 'queued' AND type IN ('scan', 'benchmark')"
                ).fetchall()
            if to_cancel:
                now = time.time()
                cancelled = []
                with db.Tx(c):
                    for j in to_cancel:
                        cur = c.execute(
                            "UPDATE jobs SET state = 'stopped', finished_at = ? WHERE id = ? AND state = 'queued'",
                            (now, j["id"]),
                        )
                        if cur.rowcount:
                            cancelled.append(j)
                for j in cancelled:
                    if j["type"] in ("action", "undo", "purge"):
                        aid = json.loads(j["params"] or "{}").get("action_id")
                        changes.close_action(c, aid, j["type"], state="stopped")
        finally:
            c.close()
        ctx.worker.stop()
        return RedirectResponse("/", status_code=303)

    return r
