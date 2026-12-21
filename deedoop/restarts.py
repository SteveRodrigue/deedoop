"""What happens to a job when deedoop stops and starts again.

Until 0.15.0 a job that was running when the container stopped carried on by
itself at the next start: the worker put it back in the queue. That is handy
after an update, but it also meant a reboot never stopped a scan, and a crash
went unnoticed. Now:

- A job that was running waits as ``interrupted`` until someone presses
  Resume or Dismiss on the Dashboard, unless the Setup option "Resume after a
  restart" (``resume_after_restart``) is on. Regrouping and emptying the
  quarantine are housekeeping and always carry on.
- deedoop leaves a marker file in ``/config`` while it runs and removes it when
  it shuts down cleanly. A marker found at start means the last run ended
  without a clean stop: a crash, a forced kill, a power cut. Then a notice
  says so, even when no job was running, and the job's scan log records it.

The marker is written once per start and once per stop, never in between, so
an idle server lets its disks spin down.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import os
import sqlite3
import time
from pathlib import Path

from . import db

log = logging.getLogger("deedoop.restarts")

MARKER = "deedoop.running"
HOUSEKEEPING = frozenset({"regroup", "purge", "prune_root"})  # always carry on: nobody asked for them
SUPERSEDED_BY_NEW = frozenset({"scan", "benchmark"})  # a new one makes an interrupted one pointless


def marker_path(config_dir: Path) -> Path:
    return Path(config_dir) / MARKER


def _read_marker(path: Path) -> dict | None:
    try:
        raw = path.read_text()
    except FileNotFoundError:
        return None
    except OSError:
        return {}
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except ValueError:
        return {}


def _write_marker(path: Path, started: float) -> None:
    try:
        # deedoop's own file in /config, not on /mnt (SC2). A half-written one still
        # counts as "was running": _read_marker only asks whether it exists.
        path.write_text(json.dumps({"pid": os.getpid(), "started": started}))
    except OSError:
        log.warning("Could not write %s; an unclean stop will not be noticed", path)


def end(config_dir: Path) -> None:
    """A clean stop: called first thing when deedoop shuts down, so even a job
    that takes a while to wind down counts as stopped on purpose."""
    try:
        marker_path(config_dir).unlink(missing_ok=True)
    except OSError:
        log.warning("Could not remove %s", marker_path(config_dir))


def begin(conn: sqlite3.Connection, config_dir: Path, now: float | None = None) -> dict:
    """At start, before the worker takes a job: work out how the last run ended,
    hold or requeue the jobs it left, and open the notices. Returns
    ``{"crashed": bool, "held": [job ids], "resumed": [job ids], "scheduled_today": bool}``."""
    now = time.time() if now is None else now
    path = marker_path(config_dir)
    prev = _read_marker(path)
    crashed = prev is not None
    last_start = (prev or {}).get("started")
    _write_marker(path, now)

    auto = bool(db.get_settings(conn)["resume_after_restart"])
    # 'running': the job never got to record how it ended. 'queued' with a start
    # time: it was told to stop for the shutdown and recorded that.
    rows = conn.execute("SELECT * FROM jobs WHERE state = 'running' OR (state = 'queued' AND started_at IS NOT NULL) "
                        "ORDER BY id").fetchall()
    out = {"crashed": crashed, "held": [], "resumed": [], "scheduled_today": False}
    noticed = False
    today = dt.datetime.fromtimestamp(now).date()
    with db.Tx(conn):
        for job in rows:
            carry_on = auto or job["type"] in HOUSEKEEPING
            conn.execute("UPDATE jobs SET state = ? WHERE id = ?",
                         ("queued" if carry_on else "interrupted", job["id"]))
            (out["resumed"] if carry_on else out["held"]).append(job["id"])
            lines = [(now, "warn", "deedoop stopped without shutting down cleanly during this job (a crash, a forced "
                                   "stop or a power cut)") if crashed else
                     (now, "info", "deedoop restarted during this job (an update, a reboot or a container stop)"),
                     (now, "info", "Carries on by itself (Setup: Resume after a restart)" if carry_on else
                      "Waits for Resume or Dismiss on the Dashboard")]
            conn.executemany("INSERT INTO scan_log(job_id, at, level, message) VALUES (?, ?, ?, ?)",
                             [(job["id"], at, level, msg) for at, level, msg in lines])
            if not carry_on and job["started_at"] and json.loads(job["params"] or "{}").get("scheduled") \
                    and dt.datetime.fromtimestamp(job["started_at"]).date() == today:
                out["scheduled_today"] = True  # the schedule does not start a second scan today
            if job["type"] in HOUSEKEEPING or (carry_on and not crashed):
                continue  # nothing to tell: it simply carries on
            conn.execute("INSERT INTO notices(kind, job_id, resumed, last_start, created_at) VALUES (?, ?, ?, ?, ?)",
                         ("crash" if crashed else "restart", job["id"], int(carry_on), last_start, now))
            noticed = True
        if crashed and not noticed:
            conn.execute("INSERT INTO notices(kind, job_id, resumed, last_start, created_at) VALUES ('crash', NULL, 0, ?, ?)",
                         (last_start, now))
    if crashed:
        log.warning("deedoop did not shut down cleanly last time (a crash, a forced stop or a power cut)%s",
                    f"; job(s) {', '.join(f'#{i}' for i in out['held'] + out['resumed'])} were running"
                    if rows else "")
    for jid in out["held"]:
        log.info("Job #%s was interrupted by the restart and waits for Resume on the Dashboard", jid)
    return out


def open_notices(conn: sqlite3.Connection, limit: int = 3) -> list[dict]:
    """Notices nobody has resumed or dismissed yet, newest first, ready for the
    templates. No paths or names in them: the status bar shows to signed-out
    visitors of the read-only view too (SC8)."""
    from .worker import JOB_NAMES

    rows = conn.execute(
        "SELECT n.*, j.type AS job_type, j.state AS job_state FROM notices n LEFT JOIN jobs j ON j.id = n.job_id "
        "WHERE n.closed_at IS NULL ORDER BY n.id DESC LIMIT ?", (limit,)).fetchall()
    out = []
    for n in rows:
        job = f"{JOB_NAMES.get(n['job_type'], 'Job')} #{n['job_id']}" if n["job_id"] else ""
        crash = n["kind"] == "crash"
        if crash:
            what = "deedoop stopped without shutting down cleanly"
            why = "a crash, a forced stop or a power cut"
        else:
            what = "deedoop restarted"
            why = "an update, a reboot or a container stop"
        if not job:
            text = f"{what} ({why}). No job was running."
        elif n["resumed"]:
            text = f"{what} ({why}) while {job} was running. It carried on by itself, as set in Setup."
        elif n["job_state"] == "interrupted":
            text = f"{what} ({why}) while {job} was running. It waits for you: Resume carries on where it " \
                   f"stopped, Dismiss leaves it stopped."
        else:
            text = f"{what} ({why}) while {job} was running. It has since been resumed, replaced or stopped."
        out.append({"id": n["id"], "kind": n["kind"], "level": "warn" if crash else "info",
                    "title": "deedoop did not stop cleanly" if crash else f"{job} was stopped by a restart",
                    "text": text, "job_id": n["job_id"], "at": n["created_at"],
                    "can_resume": n["job_state"] == "interrupted"})
    return out


def resume(conn: sqlite3.Connection, notice_id: int) -> int | None:
    """Put the notice's interrupted job back in the queue; returns its id."""
    n = conn.execute("SELECT * FROM notices WHERE id = ?", (notice_id,)).fetchone()
    if n is None:
        return None
    now = time.time()
    with db.Tx(conn):
        conn.execute("UPDATE notices SET closed_at = ? WHERE id = ? AND closed_at IS NULL", (now, notice_id))
        if n["job_id"] is None:
            return None
        cur = conn.execute("UPDATE jobs SET state = 'queued', error = NULL WHERE id = ? AND state = 'interrupted'",
                           (n["job_id"],))
        if cur.rowcount:
            conn.execute("INSERT INTO scan_log(job_id, at, level, message) VALUES (?, ?, 'info', ?)",
                         (n["job_id"], now, "Resume pressed: back in the queue"))
            return int(n["job_id"])
    return None


def dismiss(conn: sqlite3.Connection, notice_id: int) -> None:
    """Close the notice; an interrupted job it names stays stopped for good."""
    n = conn.execute("SELECT * FROM notices WHERE id = ?", (notice_id,)).fetchone()
    if n is None:
        return
    now = time.time()
    with db.Tx(conn):
        conn.execute("UPDATE notices SET closed_at = ? WHERE id = ? AND closed_at IS NULL", (now, notice_id))
        if n["job_id"] is not None:
            _stop(conn, n["job_id"], "Interrupted by a restart; dismissed", now)


def supersede(conn: sqlite3.Connection, job: sqlite3.Row | dict) -> None:
    """A new scan (or benchmark) starts: an older interrupted one of the same
    kind can no longer be resumed. Its notice stays until dismissed."""
    if job["type"] not in SUPERSEDED_BY_NEW:
        return
    now = time.time()
    with db.Tx(conn):
        for old in conn.execute("SELECT id FROM jobs WHERE type = ? AND state = 'interrupted' AND id != ?",
                                (job["type"], job["id"])).fetchall():
            _stop(conn, old["id"], f"Interrupted by a restart; replaced by #{job['id']}", now)


def _stop(conn: sqlite3.Connection, job_id: int, why: str, now: float) -> None:
    job = conn.execute("SELECT * FROM jobs WHERE id = ? AND state = 'interrupted'", (job_id,)).fetchone()
    if job is None:
        return
    conn.execute("UPDATE jobs SET state = 'stopped', error = ?, finished_at = ? WHERE id = ?", (why, now, job_id))
    conn.execute("INSERT INTO scan_log(job_id, at, level, message) VALUES (?, ?, 'info', ?)", (job_id, now, why))
    if job["type"] in ("action", "undo"):
        # A change cut short by a crash never recorded its end (changes._finish).
        # 'queued' too: a restart can come after the job started but before the
        # change touched its first file; it stayed "queued" for good (2026-12-21).
        action = json.loads(job["params"] or "{}").get("action_id")
        if action is not None:
            conn.execute("UPDATE actions SET state = 'stopped', finished_at = COALESCE(finished_at, ?) "
                         "WHERE id = ? AND state IN ('queued', 'running')", (now, action))
