"""Give the space of deleted rows back to the disk, only while nothing else runs.

SQLite reuses the pages that deleted rows leave free, but the file never gets
smaller by itself. An index made with ``auto_vacuum = INCREMENTAL`` (every
index deedoop creates, and those it converted before 0.47) hands its free pages
back a few megabytes at a time (``PRAGMA incremental_vacuum``), each step its
own short write, paced like all work on the index (indexpace.py).

An older index without it keeps its free pages for later writes. Converting it
took one full ``VACUUM``: a copy of the whole index, then the whole index
written back through the write-ahead log in one step SQLite cannot pause. On an
array disk that hits the disk at full speed for as long as it takes, so it is
not done any more (2026-12-16: every heavy task gentle on the server).

When it runs: the worker starts it when no job is queued or running and
nothing changed for ``IDLE_SECONDS`` (no job, no form sent). It runs in its own
thread at idle I/O priority, so pages keep answering: they only read, and
SQLite readers never wait for a writer in WAL mode.

It never stands in the way: a scan or any other job that is about to start,
and every form someone sends (the web guard calls :meth:`Compactor.make_way`),
interrupts it first; it carries on after the next quiet spell.
"""

from __future__ import annotations

import logging
import os
import sqlite3
import threading
import time
from pathlib import Path

from . import db, heartbeat, pace
from .control import fmt_bytes

log = logging.getLogger("deedoop.compact")

IDLE_SECONDS = 10 * 60      # nothing changed for this long
CHECK_SECONDS = 6 * 3600     # look again this often (and after every job)
STEP_PAGES = 2048            # an incremental step: 8 MB with 4 KB pages
# Free pages inside the index are reused by the next scan's writes: handing back
# a little only for the file to grow again costs writes (and parity updates) for
# nothing. Only a lasting surplus, a quarter of the file, is given back.
MIN_FREE_BYTES = 256 << 20   # below this, compacting is not worth a write
MIN_FREE_SHARE = 0.25


def stats(conn: sqlite3.Connection) -> dict:
    page = conn.execute("PRAGMA page_size").fetchone()[0]
    pages = conn.execute("PRAGMA page_count").fetchone()[0]
    free = conn.execute("PRAGMA freelist_count").fetchone()[0]
    return {"page": page, "size": pages * page, "free": free * page,
            "auto_vacuum": conn.execute("PRAGMA auto_vacuum").fetchone()[0]}


def plan(st: dict, disk_free: int = 0) -> tuple[str | None, str]:
    """What to do: ``reclaim`` (incremental steps) or None, with the reason,
    for the log. (0.41 also rewrote the whole index to put its pages back in
    order, removed in 0.42; 0.47 removed the one full VACUUM that converted an
    older index: neither can be paced, see the module's notes.)"""
    if st["auto_vacuum"] != 2:
        return None, ("this index was made before space could be given back a little at a time; its free pages "
                      "are reused by later writes")
    if st["free"] >= MIN_FREE_BYTES and st["free"] >= MIN_FREE_SHARE * st["size"]:
        return "reclaim", f"{st['free'] / 1e9:.2f} GB free inside the index"
    return None, "nothing worth giving back"


class Compactor:
    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._conn: sqlite3.Connection | None = None
        self._stop = threading.Event()
        self.last_activity = time.monotonic()
        self.last_check = 0.0
        self.last_result: dict | None = None

    # -- called by the worker and the web guard -----------------------------------------

    def touch(self) -> None:
        """Something happened (a job ended): wait for a new quiet spell, then look again."""
        self.last_activity = time.monotonic()
        self.last_check = 0.0

    def make_way(self) -> None:
        """Stop a compaction now, so a write can go ahead. Cheap when none runs."""
        self.last_activity = time.monotonic()
        with self._lock:
            running = self._thread is not None and self._thread.is_alive()
            if running:
                self._stop.set()
                if self._conn is not None:
                    self._conn.interrupt()

    def running(self) -> bool:
        with self._lock:
            return self._thread is not None and self._thread.is_alive()

    def wait(self, timeout: float = 30) -> None:
        t = self._thread
        if t is not None:
            t.join(timeout)

    def maybe_start(self) -> bool:
        """Start a compaction thread when it is quiet and one is due. True when started."""
        now = time.monotonic()
        if self.running() or now - self.last_activity < IDLE_SECONDS:
            return False
        if self.last_check and now - self.last_check < CHECK_SECONDS:
            return False
        self.last_check = now
        with self._lock:
            self._stop.clear()
            self._thread = threading.Thread(target=self._run, name="deedoop-compact", daemon=True)
            self._thread.start()
        return True

    # -- the work -----------------------------------------------------------------------

    def _run(self) -> None:
        pace.set_io_priority("gentle")  # this thread only: idle I/O class
        try:
            self.last_result = self.run_once()
        except sqlite3.OperationalError as e:
            if not self._stop.is_set():
                log.exception("compacting the index failed")
            else:  # made way between two steps
                log.info("Compacting the index stopped to make way (%s); it carries on later", e)
        except Exception:  # noqa: BLE001 - housekeeping must never take the worker down
            log.exception("compacting the index failed")

    def run_once(self) -> dict:
        conn = db.connect(self.db_path)
        db.watch(conn, stop=self._stop.is_set)
        with self._lock:
            self._conn = conn
        try:
            st = stats(conn)
            what, why = plan(st)
            if what is None:
                return {"done": None, "why": why, **st}
            started = time.monotonic()
            # paced (indexpace), so on an array disk this can take a while: say it is still at work
            with heartbeat.ticking(log, "Compacting the index", detail=self._written):
                ok = self._reclaim(conn)
                self._fold_wal(conn)
            after = stats(conn)
            took = time.monotonic() - started
            if ok:
                log.warning("Index compacted in %.0f s: %.2f GB -> %.2f GB", took, st["size"] / 1e9,
                            after["size"] / 1e9)
            else:
                log.info("Compacting the index stopped after %.0f s to make way (%.2f GB -> %.2f GB); "
                         "it carries on later", took, st["size"] / 1e9, after["size"] / 1e9)
            return {"done": what if ok else "interrupted", "why": why, "before": st["size"], **after}
        finally:
            with self._lock:
                self._conn = None
            conn.close()

    def _reclaim(self, conn: sqlite3.Connection) -> bool:
        conn.execute("PRAGMA busy_timeout=2000")
        since_fold = 0
        while not self._stop.is_set():
            free = conn.execute("PRAGMA freelist_count").fetchone()[0]
            if free == 0:
                return True
            try:
                conn.execute(f"PRAGMA incremental_vacuum({min(free, STEP_PAGES)})").fetchall()
            except sqlite3.OperationalError as e:
                if self._stop.is_set() or "interrupt" in str(e) or "locked" in str(e) or "busy" in str(e):
                    return False
                raise
            since_fold += 1
            if since_fold >= 32:  # about 256 MB: keep the write-ahead log small
                db.shrink_wal(conn)
                since_fold = 0
        return False

    def _written(self) -> str:
        """What the compaction has written so far: it goes through the write-ahead log."""
        try:
            return f"write-ahead log {fmt_bytes(os.path.getsize(str(self.db_path) + '-wal'))}"
        except OSError:
            return ""

    def _fold_wal(self, conn: sqlite3.Connection) -> None:
        """Copy the log into the index and cut it back (a full compaction wrote
        the whole index through it); readers may hold it for a moment."""
        for _ in range(30):
            if db.shrink_wal(conn) or self._stop.is_set():
                return
            self._stop.wait(1)
