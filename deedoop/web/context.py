"""Shared web application context, template setup, and cross-route helpers."""

from __future__ import annotations

import datetime as dt
import errno
import io
import json
import os
import sys
import tempfile
import threading
import zipfile
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated
from urllib.parse import quote_plus, urlencode

import anyio
from fastapi import Query, Request
from fastapi.responses import HTMLResponse, Response, StreamingResponse
from fastapi.templating import Jinja2Templates
from starlette.background import BackgroundTask

from .. import (
    __version__,
    auth,
    av,
    changes,
    db,
    queries,
    restarts,
    safepath,
    scanners,
    similar,
    totals,
)
from .. import summaries as summaries_mod
from ..archives import read_member_bytes
from ..buildinfo import REPO_URL, build_info
from ..config import AppConfig
from ..control import PHASE_NAMES, fmt_seconds, progress_view
from ..control import fmt_bytes as human_bytes
from ..imaging import NotAnImage, make_thumbnail
from ..tls import TlsInfo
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
UNRAID_FILES = "/Shares/Browse?dir=/mnt/user"  # Unraid's Shares tab, file manager at the top of the user shares

PREVIEW_MARKS = 5_000
"""Up to this many marks, the Changes page checks which ones a removal would skip."""
PLAN_LIMIT = 50_000  # files in one preview; narrow the folder or filters for more

PLACEHOLDER_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 40 30"><rect width="40" height="30" fill="#8884"/>'
    '<path d="M8 22l8-9 6 6 4-4 6 7z" fill="#8888"/></svg>'
)


class StillFailed(Exception):
    """ffmpeg found no frame to show for a video."""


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


def threshold_of(settings: dict) -> int:
    try:
        return max(0, min(int(settings["similar_threshold"]), similar.MAX_DISTANCE))
    except (TypeError, ValueError):
        return similar.DEFAULT_THRESHOLD


def _q(s: str) -> str:
    return quote_plus(s)


def _with_msg(url: str, text: str, key: str = "msg") -> str:
    base, _, frag = url.partition("#")
    sep = "&" if "?" in base else "?"
    return f"{base}{sep}{key}={_q(text)}" + (f"#{frag}" if frag else "")


def _q_params(**kw) -> str:
    return urlencode({k: v for k, v in kw.items() if v not in ("", None, 0)})


def _used(cached: Path) -> None:
    """A cached thumbnail was served: its date says so, at most once a day, so
    the cache keeps the ones people look at (worker.prune_thumbnails, issue #92)."""
    try:
        if cached.stat().st_mtime < dt.datetime.now().timestamp() - 86400:
            os.utime(cached)
    except OSError:
        pass  # it was trimmed meanwhile: made again next time


def preview_marks_limit() -> int:
    """Read PREVIEW_MARKS from ``deedoop.web.app`` so test monkeypatches apply."""
    app_mod = sys.modules.get("deedoop.web.app")
    return getattr(app_mod, "PREVIEW_MARKS", PREVIEW_MARKS)


def _make_thumbnail_fn():
    """Read make_thumbnail from ``deedoop.web.app`` so test monkeypatches apply."""
    app_mod = sys.modules.get("deedoop.web.app")
    return getattr(app_mod, "make_thumbnail", make_thumbnail)


@contextmanager
def _open_regular(path: str, size: int | None = None, mtime_ns: int | None = None, mnt: str | Path | None = None):
    """A file opened for reading only if it is a regular file, not a symbolic
    link (nor inside one), and (when given) still the size and date the scan saw."""
    p = str(path)
    if mnt is not None and not safepath.inside(p, str(mnt)):
        raise safepath.UnsafePath(f"outside {mnt}: {p}")
    with safepath.open_read(p) as f:
        st = os.fstat(f.fileno())
        if size is not None and (st.st_size, st.st_mtime_ns) != (size, mtime_ns):
            raise OSError(errno.ENOENT, "not the file the scan saw")
        yield f


def _parse_single_range(range_hdr: str, size: int) -> tuple[int, int] | None:
    if not range_hdr.lower().startswith("bytes="):
        raise ValueError("unsupported unit")
    spec = range_hdr[6:].strip()
    if not spec or "," in spec:
        return None
    if "-" not in spec:
        raise ValueError("malformed range")
    start_s, end_s = (p.strip() for p in spec.split("-", 1))
    if not start_s and not end_s:
        raise ValueError("empty range")
    if not start_s:
        suffix = int(end_s)
        if suffix <= 0 or size == 0:
            raise LookupError("unsatisfiable")
        return max(0, size - suffix), size - 1
    start = int(start_s)
    end = int(end_s) if end_s else size - 1
    if size == 0 or start < 0 or start >= size:
        raise LookupError("unsatisfiable")
    if end < start:
        raise ValueError("end before start")
    return start, min(end, size - 1)


def _iter_fd(f, remaining: int):
    try:
        while remaining > 0:
            chunk = f.read(min(65536, remaining))
            if not chunk:
                break
            remaining -= len(chunk)
            yield chunk
    finally:
        f.close()


def _stream_open_file(f, size: int, request: Request, media_type: str, headers: dict[str, str]) -> Response:
    base_headers = {**headers, "Accept-Ranges": "bytes", "Content-Disposition": "inline"}
    range_hdr = request.headers.get("range")
    if range_hdr and request.method.upper() in ("GET", "HEAD"):
        try:
            span = _parse_single_range(range_hdr, size)
        except ValueError:
            f.close()
            return Response(status_code=400)
        except LookupError:
            f.close()
            return Response(status_code=416, headers={"Content-Range": f"bytes */{size}"})
        if span is not None:
            start, end = span
            length = end - start + 1
            if request.method.upper() == "HEAD":
                f.close()
                return Response(
                    status_code=206,
                    media_type=media_type,
                    headers={**base_headers, "Content-Range": f"bytes {start}-{end}/{size}",
                             "Content-Length": str(length)},
                )
            f.seek(start)
            return StreamingResponse(
                _iter_fd(f, length),
                status_code=206,
                media_type=media_type,
                headers={**base_headers, "Content-Range": f"bytes {start}-{end}/{size}",
                         "Content-Length": str(length)},
                background=BackgroundTask(f.close),
            )
    if request.method.upper() == "HEAD":
        f.close()
        return Response(status_code=200, media_type=media_type, headers={**base_headers, "Content-Length": str(size)})
    return StreamingResponse(
        _iter_fd(f, size),
        status_code=200,
        media_type=media_type,
        headers={**base_headers, "Content-Length": str(size)},
        background=BackgroundTask(f.close),
    )


@dataclass
class AppContext:
    """Shared dependencies and helpers passed to every route module."""

    cfg: AppConfig
    worker: Worker
    pool: db.Pool
    network: security.Network
    guard: security.Guard
    setup_code: auth.SetupCode
    summaries: summaries_mod.Summaries
    templates: Jinja2Templates = field(init=False)
    tls_info: TlsInfo | None = None
    # Thumbnails are made at most two at a time, and a request waits for its
    # turn without holding one of the threads that answer pages. A list of 100
    # photos asked for 100 thumbnails at once: 40 threads read the array disk
    # together, and the next folder you opened waited behind them (12 s on a
    # simulated array disk, which made all 100 in 11 s anyway). A thumbnail
    # whose page was left while it waited is not made at all.
    thumb_slots: anyio.CapacityLimiter = field(default_factory=lambda: anyio.CapacityLimiter(2))
    # A folder of videos starts at most two ffmpeg runs at a time.
    still_slots: threading.BoundedSemaphore = field(default_factory=lambda: threading.BoundedSemaphore(2))

    def __post_init__(self) -> None:
        templates = Jinja2Templates(directory=HERE / "templates", context_processors=[self.auth_context])
        templates.env.filters["bytes"] = human_bytes
        templates.env.filters["num"] = fmt_count
        templates.env.filters["time"] = fmt_time
        templates.env.filters["tail"] = tail_path
        templates.env.filters["change_text"] = lambda ch: f"{ch[0]}: {ch[1]} → {ch[2]}"
        templates.env.filters["seconds"] = fmt_seconds
        templates.env.filters["clock"] = lambda ts: dt.datetime.fromtimestamp(ts).strftime("%H:%M:%S") if ts else ""
        templates.env.globals["version"] = __version__
        templates.env.globals["build"] = build_info()
        templates.env.globals["repo_url"] = REPO_URL
        templates.env.globals["phase_names"] = PHASE_NAMES
        templates.env.globals["job_names"] = worker_job_names
        templates.env.globals["lengths"] = queries.LENGTHS
        templates.env.globals["unraid_files"] = self.unraid_files
        self.templates = templates

    def conn(self):
        return self.pool.get()

    def ip(self, request: Request) -> str:
        return getattr(request.state, "client_ip", "") or ""

    def who(self, request: Request, c, action_id: int) -> None:
        sess = request.state.session
        c.execute("UPDATE actions SET username = ?, ip = ? WHERE id = ?", (sess.username, self.ip(request), action_id))

    def confirm(self, request: Request, c, password: str) -> str | None:
        """Dangerous actions need the password if it was typed more than 10
        minutes ago. Return an error message, or None when confirmed."""
        sess = request.state.session
        if sess.recently_confirmed():
            return None
        if not password:
            return "Enter your password to confirm."
        try:
            auth.confirm_password(c, sess, password, self.ip(request))
        except auth.AuthError as e:
            return str(e)
        return None

    def unraid_files(self, request: Request) -> str:
        """Unraid's own file manager (deedoop has no file browser: CLAUDE.md, don't
        copy Unraid). Unraid's web UI is on the same server, on its own port: http
        on port 80 unless DEEDOOP_UNRAID_URL says otherwise."""
        base = self.cfg.unraid_url
        if not base:
            host = request.url.hostname or ""
            if not host:
                return ""
            base = f"http://[{host}]" if ":" in host else f"http://{host}"
        return base + UNRAID_FILES

    def jobbar_view(self) -> tuple[dict | None, list[dict]]:
        """The running job for the status bar at the bottom of every page: what,
        which phase, how far, how fast; and any restart notice (restarts.py). No
        file names or paths, so it can show to signed-out visitors of the
        read-only view too (SC8)."""
        c = self.conn()
        try:
            active = db.active_job(c)
            queued_scan = c.execute("SELECT id FROM jobs WHERE type = 'scan' AND state = 'queued' "
                                    "ORDER BY id LIMIT 1").fetchone()
            notices = restarts.open_notices(c)
        finally:
            c.close()
        return self._jobbar(active, queued_scan), notices

    def _jobbar(self, active, queued_scan) -> dict | None:
        if active is None:
            return None
        live = self.worker.status.snapshot() if self.worker.current_job == active["id"] else {}
        pv = progress_view(live, dt.datetime.now().timestamp()) if live else {}
        return {"id": active["id"], "type": active["type"], "name": worker_job_names.get(active["type"], "Job"),
                "running": bool(live), "paused": bool(live.get("paused_since")), "pv": pv,
                "queued_scan": queued_scan["id"] if queued_scan and queued_scan["id"] != active["id"] else None}

    def auth_context(self, request: Request) -> dict:
        sess = getattr(request.state, "session", None)
        jobbar, notices = self.jobbar_view()
        return {"session": sess, "signed_in": sess is not None, "jobbar": jobbar, "restart_notices": notices,
                "parity": self.worker.parity_view(),
                "needs_confirm": sess is not None and not sess.recently_confirmed(),
                "legacy_password": self.cfg.legacy_password_set, "sysload": request.app.state.monitor.recent(),
                "public_view": getattr(request.state, "public_view", False)}

    def gate_view(self, c) -> dict:
        return changes.gate(c, self.cfg.mnt)

    def review_totals(self, c, t: int) -> dict:
        v = totals.read(c, "review").value or {}
        return v if v.get("t") == t else {"media": v.get("media"), "removals": {}}

    def reviewed_removals(self, c) -> int | None:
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

    def live_stats(self, c, snap: totals.Total | None = None) -> tuple[totals.Total, dict]:
        """The dashboard numbers with the index sizes, which are cheap and always current."""
        snap = snap or totals.read(c, "dashboard")
        stats = dict((snap.value or {}).get("stats") or {})
        size = 0
        for suffix in ("", "-wal", "-shm"):
            try:
                size += Path(str(self.cfg.db_path) + suffix).stat().st_size
            except OSError:
                pass
        stats.update(index_bytes=size, appdata_bytes=queries.appdata_bytes(self.cfg.config_dir))
        return snap, stats

    def render(self, request: Request, name: str, heavy: tuple[list, list[str]] = ((), ()), **ctx) -> HTMLResponse:
        """``heavy``: the summaries this page shows and the ids of the regions that
        show them, refetched with htmx until every one is fresh (base.html)."""
        ctx["heavy"] = summaries_mod.view(list(heavy[0]), list(heavy[1]))
        if "gate" not in ctx:
            c = self.conn()
            try:
                ctx["gate"] = self.gate_view(c)
            finally:
                c.close()
        return self.templates.TemplateResponse(request, name, {"nav": name.split(".")[0], **ctx})

    def job_view(self, c) -> dict:
        active = db.active_job(c)
        last = c.execute(
            "SELECT * FROM jobs WHERE state NOT IN ('queued', 'running') AND type = 'scan' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        live = self.worker.status.snapshot() if self.worker.current_job else {}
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
            "log_tail": self.worker.status.recent_log(8) if self.worker.current_job else [],
            "paused": self.worker.control.paused if self.worker.current_job else False,
        }

    def back(self, back: str, default: str = "/duplicates") -> str:
        return safe_next(back, default)

    def thumb_row(self, file_id: int):
        c = self.conn()
        try:
            sql = (f"SELECT f.dir, f.name, f.ext, f.size, f.mtime_ns, r.path, {queries.CONTAINER_COLS} "  # noqa: S608 - SC5: constants
                   f"FROM files f JOIN roots r ON r.id = f.root_id {queries.CONTAINER_JOINS} "
                   f"LEFT JOIN roots r1 ON r1.id = c1.root_id "
                   f"LEFT JOIN roots r2 ON r2.id = c2.root_id "
                   f"WHERE f.id = ? AND f.state = 'present' AND r.enabled = 1 "
                   f"AND (f.container_id = 0 OR (c1.state = 'present' AND r1.enabled = 1 "
                   f"AND (c1.container_id = 0 OR (c2.state = 'present' AND r2.enabled = 1))))")
            return c.execute(sql, (file_id,)).fetchone()
        finally:
            c.close()

    def make_thumb(self, file_id: int, r, dest: Path, size: int) -> Response | None:
        """Make the thumbnail at ``dest``; a response when there is none to make."""
        if dest.exists():  # another request made it while this one waited
            return None
        folder = dest.parent
        for old in folder.glob(f"{file_id}-*.jpg"):  # the file changed since
            old.unlink(missing_ok=True)
        thumb_fn = _make_thumbnail_fn()
        try:
            if r["ext"] in av.VIDEO_EXTS:
                still = self.video_still(file_id)
                if still is None:
                    return Response(status_code=404)
                thumb_fn(str(still), dest, size)
            elif r["container_id"]:
                archive = str(Path(r["path"]) / r["c1_dir"] / r["c1_name"])
                with _open_regular(archive, mnt=self.cfg.mnt):  # checked, as /media does (issue #89)
                    pass
                member = f"{r['dir']}/{r['name']}" if r["dir"] else r["name"]
                thumb_fn(io.BytesIO(read_member_bytes(archive, member)), dest, size)
            else:
                # As /media: never through a symlink swapped in after the
                # scan, and only the file the scan saw (issue #89).
                with _open_regular(str(Path(r["path"]) / r["dir"] / r["name"]),
                                   r["size"], r["mtime_ns"], mnt=self.cfg.mnt) as f:
                    thumb_fn(f, dest, size)
        except (NotAnImage, OSError, KeyError, zipfile.BadZipFile, StillFailed):
            return Response(PLACEHOLDER_SVG, media_type="image/svg+xml", headers={"Cache-Control": "max-age=300"})
        return None

    def video_still(self, file_id: int) -> Path | None:
        """A 640-pixel JPEG of a frame from a loose video, made once with ffmpeg
        and cached beside the thumbnails (DEEDOOP_THUMBS: /config or /tmp). It
        works for every video ffmpeg decodes, including AVI, WMV and other
        formats a browser cannot play, and the thumbnails of every size are
        made from it, so a video is read once. Read-only (SC1); the path reaches
        ffmpeg only through the checks in ``av`` (SC3). None when the file is
        not an indexed, unchanged, present video; StillFailed when ffmpeg finds
        no frame."""
        c = self.conn()
        try:
            r = c.execute("SELECT f.dir, f.name, f.ext, f.size, f.mtime_ns, f.container_id, f.state, r.path, "
                          "av.duration FROM files f JOIN roots r ON r.id = f.root_id "
                          "LEFT JOIN av ON av.file_id = f.id WHERE f.id = ? AND r.enabled = 1",
                          (file_id,)).fetchone()
        finally:
            c.close()
        if r is None or r["container_id"] or r["state"] != "present" or r["ext"] not in av.VIDEO_EXTS:
            return None
        folder = self.cfg.thumbs_dir / "poster" / f"{file_id % 256:02x}"
        dest = folder / f"{file_id}-{r['mtime_ns']}-{r['size']}.jpg"
        if dest.exists():
            return dest
        path = Path(r["path"]) / r["dir"] / r["name"]
        if not safepath.inside(str(path), str(self.cfg.mnt)):
            return None
        try:
            with safepath.open_read(str(path)) as f:
                st = os.fstat(f.fileno())
        except OSError:
            return None
        if (st.st_size, st.st_mtime_ns) != (r["size"], r["mtime_ns"]):
            return None
        # The middle of the video when the scan knows its length, else a few
        # seconds in; the first frame when that finds none (a short clip).
        t = (r["duration"] or 0) / 2 or 5.0
        with self.still_slots:
            if dest.exists():  # another request made it while this one waited
                return dest
            try:
                with safepath.open_read(str(path)) as f:
                    st = os.fstat(f.fileno())
            except OSError:
                return None
            if (st.st_size, st.st_mtime_ns) != (r["size"], r["mtime_ns"]):
                return None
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
            fd, tmp = tempfile.mkstemp(dir=folder, prefix=f".{dest.name}.", suffix=".tmp")
            try:
                try:
                    tf = os.fdopen(fd, "wb")
                except BaseException:
                    os.close(fd)
                    raise
                with tf:
                    tf.write(data)
                Path(tmp).replace(dest)
            except BaseException:
                Path(tmp).unlink(missing_ok=True)
                raise
        return dest
