"""Background worker: runs queued jobs one at a time and the nightly schedule.

The worker shares the process with the web server but does all disk
reading itself; the web UI only reads the index, queues jobs and flips the
pause/stop switches.
"""

from __future__ import annotations

import datetime as dt
import faulthandler
import json
import logging
import multiprocessing
import os
import signal
import sqlite3
import sys
import threading
import time
import traceback
from pathlib import Path

from . import changes, db, dirty, heartbeat, indexpace, pace, parity, prune, restarts, scanners, similar, totals
from .archive_index import refresh_coverage
from .benchmark import BenchConfig, disk_paths_for_benchmark, run_benchmark
from .compact import Compactor
from .config import AppConfig
from .control import Control, JobProblem, Status, Stopped, fmt_seconds
from .discovery import list_disks
from .engine import Scan, ScanContext, drop_methods, regroup, run_scan, similar_threshold

log = logging.getLogger("deedoop.worker")

PERSIST_SECONDS = 5.0
# The index on an array disk: fewer progress writes (each one updates parity).
# The pages read the running job's progress from the worker, not from here: this
# copy is for after a restart, so a minute of it is all a crash can lose.
ARRAY_PERSIST_SECONDS = 60.0
WAL_SHRINK_SECONDS = 60.0
LOCKED_TELL_SECONDS = 600.0  # a busy index is said in the container log at most this often
# With nothing to run, the worker looks at the schedule and the queue this often.
# A job queued from the web wakes it at once (wake()); the tick only serves the
# schedule and the hourly checks, so it reads the index 4x less than every 15 s.
IDLE_SECONDS = 60.0
PARITY_POLL_SECONDS = 10.0  # var.ini is on Unraid's RAM disk: reading it wakes no disk
WATCH_SECONDS = 1.0         # how often the heartbeat looks at the running job (heartbeat.py)
STACK_SIGNAL = getattr(signal, "SIGUSR1", None)  # asks a job's process for its Python stack


def _parse_hhmm(s: str) -> dt.time:
    h, m = s.split(":")
    return dt.time(int(h), int(m))


def in_window(now: dt.datetime, start: str, end: str) -> bool:
    """True when ``now`` lies in the daily window [start, end), which may wrap midnight."""
    s, e, t = _parse_hhmm(start), _parse_hhmm(end), now.time()
    if s == e:
        return True
    return s <= t < e if s < e else (t >= s or t < e)


JOB_NAMES = {"scan": "Scan", "benchmark": "Benchmark", "action": "Change", "undo": "Undo",
             "purge": "Emptying quarantine", "regroup": "Regrouping", "recount": "Recount",
             "prune_root": "Removing folder"}


def _last_run(conn, job) -> dict:
    """The progress of the last job of the same kind that finished: how long
    its phases and steps took, for the heartbeat's "slower than last time"."""
    row = conn.execute("SELECT progress FROM jobs WHERE type = ? AND state = 'done' AND id != ? AND progress IS NOT NULL "
                       "ORDER BY id DESC LIMIT 1", (job["type"], job["id"])).fetchone()
    try:
        return json.loads(row["progress"]) or {} if row else {}
    except (TypeError, ValueError):
        return {}


def _outcome(state: str, error: str | None, result: dict, snap: dict) -> tuple[str, str]:
    took = fmt_seconds(snap.get("active", 0.0))
    if state == "done":
        bits = []
        if "groups" in result:
            bits.append(f"{result['groups']:,} exact groups")
        if "image_groups" in result:
            bits.append(f"{result['image_groups']:,} photos with other metadata")
        if "media_groups" in result:
            bits.append(f"{result['media_groups']:,} recordings with other tags")
        if snap.get("log_dropped"):
            bits.append(f"{snap['log_dropped']:,} more log lines not kept")
        return "info", f"Finished in {took}" + (": " + ", ".join(bits) if bits else "")
    if state == "queued":  # told to stop for a shutdown; restarts.begin decides what happens next
        return "info", f"Stopped by a restart of deedoop after {took}"
    if state == "stopped":
        return "warn", f"Stopped after {took}: {error}"
    return "error", f"Failed after {took}: {(error or '').splitlines()[0] if error else 'unknown error'}"


class JobLogHandler(logging.Handler):
    """Copies warnings from the scan modules into the scan log of the running
    job. Only these modules: the web and sign-in modules stay out, so the log
    never holds a setup code or a user name (SC8)."""

    SOURCES = ("deedoop.engine", "deedoop.scanner", "deedoop.archive_index", "deedoop.media_index",
               "deedoop.metadata", "deedoop.av", "deedoop.changes")

    def __init__(self, status: Status):
        super().__init__(logging.WARNING)
        self.status = status

    def emit(self, record: logging.LogRecord) -> None:
        if record.name not in self.SOURCES:
            return
        try:
            # already in the container log: Python logging wrote it there
            self.status.log("error" if record.levelno >= logging.ERROR else "warn", record.getMessage(), echo=False)
        except Exception:  # noqa: BLE001 - logging must never break a job
            self.handleError(record)


THUMB_CHECK_SECONDS = 86400.0  # how often the thumbnail cache is walked and trimmed


def prune_thumbnails(folder, limit: int) -> int:
    """Keep the thumbnail cache under ``limit`` bytes, removing the files used
    longest ago (their modification time: the web UI sets it again, at most
    once a day, each time it serves one from the cache). Returns the bytes removed."""
    files = []
    for dirpath, _, names in os.walk(folder):
        for n in names:
            p = os.path.join(dirpath, n)
            try:
                st = os.stat(p)
            except OSError:
                continue
            files.append((st.st_mtime, st.st_size, p))
    total = sum(f[1] for f in files)
    removed = 0
    for _, size, p in sorted(files):
        if total - removed <= limit:
            break
        try:
            Path(p).unlink(missing_ok=True)  # SC2 covers /mnt; this is deedoop's own cache in /config
            removed += size
        except OSError:
            continue
    return removed


def execute(cfg: AppConfig, bench_cfg: BenchConfig, job: dict, params: dict, control: Control,
            status: Status) -> tuple[str, str | None, dict]:
    """Run one job; returns (state, error, result). Called in the job's own
    process (see :func:`_job_process`), or in the worker thread in tests."""
    conn = db.connect(cfg.db_path)
    try:
        state, error, result = "done", None, {}
        change_ctx = None
        recount: list[str] | None = None  # the totals this job can have moved (None: all)
        try:
            if job["type"] == "scan":
                result = run_scan(ScanContext(cfg.db_path, cfg.mnt, job["id"], control, status))
            elif job["type"] == "benchmark":
                paths = disk_paths_for_benchmark(conn, list_disks(cfg.mnt))
                bench = run_benchmark(paths, bench_cfg, control, progress=lambda **kw: status.set(**kw))
                conn.execute("INSERT INTO benchmarks(created_at, result) VALUES (?, ?)",
                             (bench["created_at"], json.dumps(bench)))
                result = {"benchmark": True}
            elif job["type"] == "regroup":
                status.set(phase="group")
                s = db.get_settings(conn)
                if params.get("similar"):
                    # The match closeness changed in Review: only the similar
                    # groups, the archives' coverage and the Review counts.
                    on = bool(s["similar_matching"]) and scanners.active(s, "photo")
                    t = similar_threshold(s) if on else None
                    status.set(step="similar photos")
                    if t is not None:
                        similar.rebuild_similar_groups(conn, t)
                    status.set(step="archive coverage")
                    refresh_coverage(conn, t)
                    totals.after_review(conn, "similar")
                    recount = ["review"]
                elif "drop" in params:
                    # A method was turned off in Setup: drop what it found.
                    result = drop_methods(conn, s, set(params["drop"]), checkpoint=control.checkpoint)
                    for m in params["drop"]:
                        totals.after_review(conn, m)
                    recount = ["dashboard", "method_counts", "review"]  # files and checks did not move
                else:
                    # The archive scanner was turned off: archive members stop
                    # counting in the exact groups, rebuilt from the index.
                    result = regroup(conn, s, status=status)
            elif job["type"] == "prune_root":
                root = conn.execute("SELECT * FROM roots WHERE id = ?", (params["root_id"],)).fetchone()
                if root is not None and not root["enabled"]:
                    status.set(phase="group", step="removing folder")
                    n = prune.drop_root(conn, root, delete_root=True, checkpoint=control.checkpoint)
                    s = db.get_settings(conn)
                    changed = dirty.read(conn)
                    if not changed.empty:
                        scan = Scan(ScanContext(cfg.db_path, cfg.mnt, job["id"], control, status), conn, s, [],
                                    max(1, int(s["min_size"])), changed=None if changed.full else changed)
                        regroup(conn, s, scan=scan)
                    result = {"dropped": n}
            elif job["type"] == "recount":
                pass  # "Recount totals" in Setup: only the totals, below
            elif job["type"] in ("action", "undo", "purge"):
                run = {"action": changes.run_action, "undo": changes.run_undo,
                       "purge": changes.run_purge}[job["type"]]
                seqs = params.get("seqs")
                change_ctx = changes.RunContext(cfg.db_path, cfg.mnt, params["action_id"], control, status,
                                                job_id=job["id"], seqs=tuple(seqs) if seqs is not None else None)
                with totals.quarantine_change(conn, params["action_id"], job["type"], job["id"]):
                    result = run(change_ctx)
            else:
                raise ValueError(f"unknown job type {job['type']}")
        except Stopped as e:
            state, error = ("queued", None) if str(e) == "shutdown" else ("stopped", str(e))
        except JobProblem as e:
            log.warning("job %s: %s", job["id"], e)
            state, error = "failed", str(e)
        except Exception as e:
            log.exception("job %s failed", job["id"])
            state, error = "failed", f"{type(e).__name__}: {e}\n{traceback.format_exc(limit=5)}"
        unchanged = job["type"] == "scan" and isinstance(result, dict) and result.get("unchanged")
        if job["type"] in totals.WRITES_TOTALS and state in ("done", "failed") and not unchanged:
            # The pages' totals, worked out now while the index is in memory
            # (totals.py). A stopped job keeps the last ones; Recount fixes them.
            status.set(phase="totals", current="")
            try:
                # A change already moved them by what it touched (totals.ChangeTotals):
                # only the Review counts are worked out again, from the review pairs.
                keys = totals.AFTER_CHANGE_RECOUNT if change_ctx is not None and change_ctx.totals_patched else recount
                took = totals.refresh(conn, job["type"], job["id"], keys=keys,
                                      on_step=lambda key: status.set(step=totals.STEP_NAMES.get(key, key)))
                spent = sum(took.values())
                if spent >= 30:
                    status.log("info", f"Updated the page totals in {fmt_seconds(spent)}")
            except Exception as e:  # noqa: BLE001 - the job's own outcome stands; the old totals stay
                log.exception("job %s: updating the page totals failed", job["id"])
                status.log("warn", f"Could not update the page totals ({type(e).__name__}); "
                                   "the pages show the last ones. Recount totals in Setup tries again.")
        return state, error, result
    finally:
        conn.close()


SEND_SECONDS = 0.5   # how often the job's process sends its progress to the web process
JOB_NICE = 10        # the job's process gives way to the web pages for CPU
# The job's process waits this long for the write lock (see db.BUSY_MS): a scan
# is in no hurry, but one "database is locked" used to end it after hours.
JOB_BUSY_MS = 15 * 60 * 1000


def _lower_io_priority(cfg: AppConfig) -> None:
    """Before any thread starts, so the disk threads, ExifTool and ffmpeg inherit it."""
    try:
        c = db.connect(cfg.db_path)
        try:
            settings = db.get_settings(c)
            which = pace.pace_of(settings)
            indexpace.set_target(settings)  # the index is paced at any scan speed (indexpace.py)
        finally:
            c.close()
    except Exception:  # noqa: BLE001 - no settings yet: be gentle
        which = "gentle"
    pace.set_io_priority(which)
    pace.set_cpu_pace(which)  # gentle: ffmpeg decodes with one thread


def _job_process(cfg: AppConfig, bench_cfg: BenchConfig, job: dict, params: dict, control: Control,
                 start: dict, pipe) -> None:
    """The job's own process. A scan is mostly Python code walking folders and
    writing the index; in the web server's process it held the interpreter
    lock so often that every page waited for it. Here it can't, and at a
    lower CPU priority the pages come first."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    db.set_patience(JOB_BUSY_MS)
    try:
        os.nice(JOB_NICE)
    except OSError:
        pass
    if job["type"] != "benchmark":  # the benchmark measures the disks as a scan at full speed would see them
        _lower_io_priority(cfg)
    if STACK_SIGNAL is not None:
        # The heartbeat asks for this after a long stall: every thread's stack, in the container log.
        faulthandler.register(STACK_SIGNAL, file=sys.stderr, all_threads=True)
    status = Status(echo=True)  # its lines go to the container log from here (the web process only mirrors them)
    status.mirror(start, [])
    logging.getLogger("deedoop").addHandler(JobLogHandler(status))
    done = threading.Event()
    pipe_lock = threading.Lock()
    sent = 0
    closed = False

    def send(final: tuple | None = None) -> None:
        nonlocal sent
        with pipe_lock:
            if closed or (final is None and done.is_set()):
                return
            if control.paused != bool(status.raw().get("paused_since")):
                status.paused(control.paused)
            status.note(db=db.activity())  # what the heartbeat needs to say why a step is quiet
            lines, sent = status.log_since(sent)
            pipe.send(("done", status.raw(), lines, final) if final else ("status", status.raw(), lines, None))

    def sender() -> None:
        while not done.wait(SEND_SECONDS):
            send()

    t = threading.Thread(target=sender, name="deedoop-job-progress", daemon=True)
    t.start()
    try:
        outcome = execute(cfg, bench_cfg, job, params, control, status)
    finally:
        done.set()
        t.join(2)
    send(outcome)
    with pipe_lock:
        closed = True
        pipe.close()


class Worker:
    def __init__(self, cfg: AppConfig, bench_cfg: BenchConfig | None = None, isolate: bool = False):
        """``isolate``: run each job in its own process (the app does; most
        tests run jobs in the worker thread, which is quicker to start)."""
        self.cfg = cfg
        self.bench_cfg = bench_cfg or BenchConfig()
        self.isolate = isolate
        self._mp = multiprocessing.get_context("spawn") if isolate else None
        self.status = Status(echo=True)
        self.control = Control()
        self._proc = None  # the running job's process
        self._log_handler = JobLogHandler(self.status)
        self.current_job: int | None = None
        self._wake = threading.Event()
        self._quit = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_schedule_day: dt.date | None = None
        # Gives free space in the index back to the disk while nothing runs (compact.py).
        self.compactor = Compactor(cfg.db_path)
        # Unraid's parity checks and rebuilds (parity.py): jobs wait while one runs.
        self.array = parity.ArrayState(parity.MISSING)
        self._parity_lock = threading.Lock()
        self._pause_for_parity = True    # the Setup option, read again after a settings save (wake)
        self._settings_dirty = True
        self._user_paused = False        # Pause pressed: the end of a parity check doesn't undo it
        self._parity_held = False        # the running job is paused for the array operation
        self._parity_override = False    # "Run anyway": until this operation is over
        self._watcher: threading.Thread | None = None

    # -- lifecycle ----------------------------------------------------------

    def start(self) -> None:
        conn = db.connect(self.cfg.db_path)
        try:
            # A job that was running when deedoop stopped waits for Resume on the
            # Dashboard (or carries on, if Setup says so); an unclean stop is noticed.
            began = restarts.begin(conn, self.cfg.config_dir)
            self._settle_changes(conn)
        finally:
            conn.close()
        if began["scheduled_today"]:
            self._last_schedule_day = dt.date.today()  # today's scheduled scan was interrupted: no second one
        logging.getLogger("deedoop").addHandler(self._log_handler)
        self._check_parity()  # before the first job: one queued during a parity check waits
        self._thread = threading.Thread(target=self._loop, name="deedoop-worker", daemon=True)
        self._thread.start()
        self._watcher = threading.Thread(target=self._watch_parity, name="deedoop-parity", daemon=True)
        self._watcher.start()

    @staticmethod
    def _settle_changes(conn: sqlite3.Connection) -> None:
        """A change whose job is over never stays "queued" (changes.settle_orphans)."""
        try:
            for aid in changes.settle_orphans(conn):
                log.warning("Change %s was still marked queued or running after its job ended; closed it", aid)
        except sqlite3.Error:  # a locked index: the next job or start tries again
            log.warning("Could not check for changes left marked queued; will try again", exc_info=True)

    def shutdown(self, timeout: float = 10) -> None:
        restarts.end(self.cfg.config_dir)  # a clean stop, even if the job takes a while to wind down
        self._quit.set()
        self.compactor.make_way()
        if self.current_job is not None:
            self.control.stop("shutdown")
        self._wake.set()
        if self._thread:
            self._thread.join(timeout)
        logging.getLogger("deedoop").removeHandler(self._log_handler)

    def wake(self) -> None:
        self._settings_dirty = True  # a form was saved: the parity option may have changed
        self._wake.set()

    def make_way(self) -> None:
        """A write is coming (a form was sent): stop compacting the index now."""
        self.compactor.make_way()

    def _clear_the_way(self) -> None:
        """Before the worker itself writes: stop a compaction and wait for it to let go."""
        self.compactor.make_way()
        self.compactor.wait(60)

    # -- controls -----------------------------------------------------------

    def pause(self) -> None:
        with self._parity_lock:
            self._user_paused = True
            if self.current_job is not None and not self.control.paused:
                self.status.log("info", "Paused")
            self.control.pause()
            self.status.paused(True)

    def resume(self) -> None:
        with self._parity_lock:
            self._user_paused = False
            if self.array.running and (self._parity_held or self.holding):
                # "Run anyway": the admin chose to share the disks with Unraid this time.
                self._parity_override = True
                self._parity_held = False
                self.status.log("info", f"Running anyway during the {self.array.op.label.lower()}")
            elif self.current_job is not None and self.control.paused:
                self.status.log("info", "Resumed")
            self.status.paused(False)
            self.control.resume()
        self._wake.set()

    def stop(self) -> None:
        if self.current_job is not None:
            self.status.log("info", "Stop requested")
        self.status.paused(False)
        self.control.stop("stopped by user")

    # -- Unraid parity checks (parity.py) -------------------------------------

    @property
    def holding(self) -> bool:
        """Jobs wait now: Unraid runs a parity check, sync, rebuild or clear, the
        Setup option is on, and nobody pressed Run anyway for this one."""
        return self._pause_for_parity and self.array.running and not self._parity_override

    def parity_view(self) -> dict:
        """For the pages: what Unraid is doing and whether jobs wait for it. No
        paths or other fields of var.ini (SC8), so signed-out visitors may see it."""
        a = self.array
        return {"state": a.state, "op": a.op.as_dict() if a.op else None, "enabled": self._pause_for_parity,
                "holding": self.holding, "held": self._parity_held,
                "overridden": self._parity_override and a.running}

    def _watch_parity(self) -> None:
        while not self._quit.wait(PARITY_POLL_SECONDS):
            try:
                self._check_parity()
                self._check_schedule_window()
            except Exception:  # never let the watcher die
                log.exception("checking Unraid's array state failed")

    def _check_parity(self) -> None:
        was_holding = self.holding
        if self._settings_dirty:
            self._settings_dirty = False
            conn = db.connect_web(self.cfg.db_path)
            try:
                self._pause_for_parity = bool(db.get_settings(conn)["pause_for_parity"])
            finally:
                conn.close()
        state = parity.read()
        with self._parity_lock:
            before = self.array
            self.array = state
            if state.running and self.current_job is not None and self.status.value("type") == "benchmark" \
                    and not self.control.stopping:
                # Its numbers would include Unraid's reads: stop it, whatever the Setup option says.
                self.status.log("warn", f"Unraid started a {state.op.label.lower()}: the benchmark stopped, "
                                        "its numbers would be wrong. Run it again when that ends.")
                self.control.stop(f"Unraid started a {state.op.label.lower()}")
            if state.op is None:
                self._parity_override = False  # the operation is over: the next one waits again
            if self.holding and not self._parity_held and self.current_job is not None \
                    and not self.control.stopping:
                self._parity_held = True
                self.status.log("info", f"Unraid started a {state.op.label.lower()}: paused until it ends "
                                        f"(Setup, Unraid parity checks)")
                self.control.pause()
                self.status.paused(True)
            elif not self.holding and self._parity_held:
                self._parity_held = False
                if self.current_job is not None and not self._user_paused:
                    what = (before.op.label if before.op else "Parity check")
                    self.status.log("info", f"{what} {'paused by Unraid' if state.op else 'over'}: carrying on"
                                    if self._pause_for_parity else "Waiting for parity checks turned off: carrying on")
                    self.status.paused(False)
                    self.control.resume()
            now_holding = self.holding
        if now_holding and (not was_holding or self.compactor.running()):
            self.compactor.make_way()
        if before.running and not self.holding:
            self._wake.set()  # a job that waited in the queue starts now

    # -- loop ---------------------------------------------------------------

    def _loop(self) -> None:
        while not self._quit.is_set():
            try:
                self._check_schedule()
                self._check_purges()
                ran = self._run_next()
                if not ran:
                    self._housekeeping()
            except Exception:  # never let the worker die
                log.exception("worker loop error")
                ran = False
            if not ran:
                self._wake.wait(IDLE_SECONDS)
                self._wake.clear()

    _last_purge_check = 0.0
    _last_thumb_check = 0.0

    def _check_purges(self) -> None:
        """Hourly: queue the deletion of quarantines older than the setting.
        Daily: trim the thumbnail cache (walking it every hour kept an array
        disk holding /config awake, issue #92)."""
        if time.time() - self._last_purge_check < 3600:
            return
        self._last_purge_check = time.time()
        thumbs = time.time() - self._last_thumb_check >= THUMB_CHECK_SECONDS
        if thumbs:
            self._last_thumb_check = time.time()
            prune_thumbnails(self.cfg.thumbs_dir, self.cfg.thumb_cache_bytes)
        conn = db.connect(self.cfg.db_path)
        try:
            if thumbs:  # thumbnails of files the index dropped (prune.py)
                prune.drop_orphan_thumbnails(conn, self.cfg.thumbs_dir)
            if self.compactor.running():
                self._last_purge_check = 0.0  # it writes: once the compaction is done
                return
            # Once after an upgrade: the Dashboard's quarantine total, counted
            # from the changes' journal (a few rows per change, not the index).
            totals.save_quarantine_if_missing(conn)
            if changes.gate(conn, self.cfg.mnt)["open"]:
                changes.enqueue_due_purges(conn, int(db.get_settings(conn)["quarantine_days"] or 0))
        finally:
            conn.close()

    def _housekeeping(self) -> None:
        """Nothing to run: compact the index if it has been quiet for a while (compact.py)."""
        if self.current_job is not None or self._quit.is_set() or self.holding:
            return  # compacting writes the index: not during a parity check either
        conn = db.connect(self.cfg.db_path)
        try:
            if db.active_job(conn) is not None:
                return
        finally:
            conn.close()
        self.compactor.maybe_start()

    def _check_schedule(self) -> None:
        wconn = db.connect_web(self.cfg.db_path)
        try:
            s = db.get_settings(wconn)
        finally:
            wconn.close()
        if not s["schedule_enabled"]:
            return
        now = dt.datetime.now()
        if not in_window(now, s["schedule_start"], s["schedule_end"]) or self._last_schedule_day == now.date():
            return
        conn = db.connect(self.cfg.db_path)
        try:
            if db.active_job(conn) is None:
                self._last_schedule_day = now.date()
                self._clear_the_way()
                db.enqueue_job(conn, "scan", {"scheduled": True})
        finally:
            conn.close()

    def _check_schedule_window(self) -> None:
        """Stop a running scheduled job when the nightly schedule window ends."""
        with self._parity_lock:
            if self.current_job is None or not self._job_is_scheduled or self.control.stopping:
                return
        wconn = db.connect_web(self.cfg.db_path)
        try:
            s = db.get_settings(wconn)
        finally:
            wconn.close()
        if not s["schedule_enabled"] or in_window(dt.datetime.now(), s["schedule_start"], s["schedule_end"]):
            return
        with self._parity_lock:
            if self.current_job is not None and self._job_is_scheduled and not self.control.stopping:
                self.status.log("info", "Schedule window ended: stopping; the next window carries on")
                self.control.stop("schedule window ended")

    _job_is_scheduled = False

    def _run_next(self) -> bool:
        conn = db.connect(self.cfg.db_path)
        try:
            job = conn.execute("SELECT * FROM jobs WHERE state = 'queued' ORDER BY id LIMIT 1").fetchone()
            if job is None or self.holding:
                return False  # during a parity check the job waits in the queue (parity.py)
            if job["type"] == "benchmark" and self.array.running:
                return False  # it would measure the parity check too, even with "Run anyway"
            params = json.loads(job["params"])
            self._clear_the_way()  # a compaction of the index stops for the job
            with self._parity_lock:
                self.control = Control(self._mp)
                self._user_paused = self._parity_held = False
                self.current_job = job["id"]
                self._job_is_scheduled = bool(params.get("scheduled"))
            prior = None
            if job["started_at"] and job["progress"]:
                try:
                    loaded = json.loads(job["progress"])
                    if isinstance(loaded, dict):
                        prior = loaded
                except ValueError:
                    pass
            self.status.reset(prior=prior, job=job["id"], type=job["type"], phase="starting")
            db.prune_logs(conn)
            self.status.log("info", f"{JOB_NAMES.get(job['type'], job['type'])} #{job['id']} "
                                    f"{'resumed' if job['started_at'] else 'started'}"
                                    f"{' (scheduled)' if params.get('scheduled') else ''}")
            conn.execute(
                "UPDATE jobs SET state = 'running', started_at = COALESCE(started_at, ?), error = NULL "
                "WHERE id = ?",
                (time.time(), job["id"]),
            )
            restarts.supersede(conn, job)
            stop_persist = threading.Event()
            persister = threading.Thread(target=self._persist, args=(job["id"], stop_persist), daemon=True)
            persister.start()
            watcher = heartbeat.Watcher(self.status, detail=db.get_settings(conn).get("log_detail", "normal"),
                                        last=_last_run(conn, job), on_stall=self._dump_stacks)
            watching = threading.Thread(target=self._watch, args=(watcher, stop_persist), name="deedoop-heartbeat",
                                        daemon=True)
            watching.start()
            try:
                state, error, result = self._run_job(dict(job), params)
            finally:
                stop_persist.set()
                persister.join(2)
                watching.join(2)
            self.status.set(phase="done")
            self.status.log(*_outcome(state, error, result, self.status.snapshot()))
            db.add_log(conn, job["id"], self.status.drain_log())
            snap = self.status.snapshot()
            snap["result"] = result
            conn.execute(
                "UPDATE jobs SET state = ?, error = ?, progress = ?, finished_at = ? WHERE id = ?",
                (state, error, json.dumps(snap), None if state == "queued" else time.time(), job["id"]),
            )
            if job["type"] in ("action", "undo", "purge") and state != "queued":
                # its process may have died before recording how it ended (issue #68)
                changes.close_action(conn, params.get("action_id"), job["type"])
            self._settle_changes(conn)
            self.compactor.touch()  # after a quiet spell, see whether there is space to give back
            return state != "queued"
        finally:
            with self._parity_lock:
                self.current_job = None
                self._parity_held = False
                self._job_is_scheduled = False
            conn.close()

    def _watch(self, watcher: heartbeat.Watcher, stop: threading.Event) -> None:
        """Progress lines and heartbeats in the running job's log (heartbeat.py)."""
        failed = False
        last_sched = time.monotonic() - PARITY_POLL_SECONDS
        while not stop.wait(WATCH_SECONDS):
            try:
                if not self.isolate:  # the job runs in this process: its database activity is here
                    self.status.note(db=db.activity())
                watcher.tick()
                if time.monotonic() - last_sched >= PARITY_POLL_SECONDS:
                    last_sched = time.monotonic()
                    self._check_schedule_window()
            except Exception:  # noqa: BLE001 - the heartbeat must never stop a job
                if not failed:
                    log.exception("the job's heartbeat failed")
                failed = True

    def _dump_stacks(self) -> None:
        """Every thread's Python stack of the running job, to the container log:
        where a job that stopped moving sits, for a bug report."""
        proc = self._proc
        log.warning("job %s has made no progress for a long while; its threads' stacks follow", self.current_job)
        if proc is not None and proc.is_alive() and STACK_SIGNAL is not None:
            os.kill(proc.pid, STACK_SIGNAL)  # its faulthandler writes them (see _job_process)
            return
        names = {t.ident: t.name for t in threading.enumerate()}
        for ident, frame in sys._current_frames().items():
            log.warning("thread %s:\n%s", names.get(ident, ident), "".join(traceback.format_stack(frame)).rstrip())

    def _persist(self, job_id: int, stop: threading.Event) -> None:
        conn = db.connect(self.cfg.db_path)
        last_shrink = time.monotonic()
        try:
            every = ARRAY_PERSIST_SECONDS if pace.index_on_array(self.cfg.config_dir, self.cfg.mnt) else PERSIST_SECONDS
            saved = ""
            wal = f"{self.cfg.db_path}-wal"
            lines: list[tuple[float, str, str]] = []  # drained, not yet written
            told = 0.0
            while not stop.wait(every):
                # 2026-12-13: the job held the index write lock for longer
                # than the busy timeout while it rebuilt the groups; the first
                # "database is locked" ended this loop, so the job's progress and
                # log lines were not saved again until it ended. A locked index
                # now only means: try again next time, with nothing lost.
                try:
                    now = json.dumps(self.status.snapshot())
                    if now != saved:  # a paused or quiet job writes nothing
                        conn.execute("UPDATE jobs SET progress = ? WHERE id = ?", (now, job_id))
                        saved = now
                    lines += self.status.drain_log()
                    db.add_log(conn, job_id, lines)
                    lines = []
                    # A long scan writes constantly while pages read: the automatic
                    # checkpoints rarely find the log free, so it kept growing. The
                    # log is copied every minute and cut back only when over its limit.
                    if time.monotonic() - last_shrink > WAL_SHRINK_SECONDS:
                        last_shrink = time.monotonic()
                        try:
                            big = os.path.getsize(wal) > db.WAL_SIZE_LIMIT
                        except OSError:
                            big = False
                        db.shrink_wal(conn, truncate=big)
                except sqlite3.OperationalError as e:
                    if not db._busy_error(e):  # noqa: SLF001 - the one test of a busy index
                        raise
                    if time.monotonic() - told > LOCKED_TELL_SECONDS:
                        told = time.monotonic()
                        log.warning("job %s: the index is busy with the job's own writes; its progress and %d log "
                                    "lines are saved when it is free", job_id, len(lines))
            if lines:  # the job ended while the index was busy: the worker writes the rest after it
                self.status.unflush(len(lines))
        except Exception:
            log.exception("progress persist failed")
        finally:
            conn.close()

    def _run_job(self, job: dict, params: dict) -> tuple[str, str | None, dict]:
        if not self.isolate:
            return execute(self.cfg, self.bench_cfg, job, params, self.control, self.status)
        parent, child = self._mp.Pipe(duplex=False)
        proc = self._mp.Process(target=_job_process, name=f"deedoop-job-{job['id']}", daemon=True,
                                args=(self.cfg, self.bench_cfg, job, params, self.control, self.status.raw(), child))
        proc.start()
        self._proc = proc
        child.close()
        outcome = None
        try:
            while outcome is None:
                if parent.poll(1.0):
                    try:
                        kind, data, lines, final = parent.recv()
                    except EOFError:
                        break
                    self.status.mirror(data, lines)
                    if kind == "done":
                        outcome = final
                elif not proc.is_alive():
                    break
        finally:
            self._proc = None
            proc.join(10)
            if proc.is_alive():
                proc.kill()
            parent.close()
        if outcome is None:
            # Killed (out of memory, say) or crashed without a word: never leave the job "running".
            log.error("job %s: its process ended unexpectedly (exit code %s)", job["id"], proc.exitcode)
            return "failed", (f"The job's process ended unexpectedly (exit code {proc.exitcode}), for example "
                              "because the container ran out of memory. See the container log."), {}
        return outcome
