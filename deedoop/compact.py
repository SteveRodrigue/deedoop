"""Give the space of deleted rows back to the disk, only while nothing else runs.

SQLite reuses the pages that deleted rows leave free, but the file never gets
smaller by itself. The index is set to ``auto_vacuum = INCREMENTAL`` once, which
takes one full ``VACUUM`` (a copy of the whole index). From then on the free
pages are handed back a few megabytes at a time (``PRAGMA incremental_vacuum``),
each step its own short write.

When it runs: the worker starts it when no job is queued or running and
nothing changed for ``IDLE_SECONDS`` (no job, no form sent). It runs in its own
thread at idle I/O priority, so pages keep answering: they only read, and
SQLite readers never wait for a writer in WAL mode.

It never stands in the way: a scan or any other job that is about to start,
and every form someone sends (the web guard calls :meth:`Compactor.make_way`),
interrupts it first. An interrupted ``VACUUM`` is rolled back at once and leaves
the index as it was; it is tried again after the next quiet spell.

The one full ``VACUUM`` writes the whole index twice (a temporary copy beside
it, then through the write-ahead log), so it needs that much free space next to
the index and is skipped with a log line when it is not there. With the index
on an array disk it can take a while; the log says when it starts and ends.
"""

from __future__ import annotations

import logging
import os
import shutil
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
MIN_FREE_BYTES = 64 << 20    # below this, compacting is not worth a write
MIN_FREE_SHARE = 0.02
SPACE_MARGIN = 256 << 20


def stats(conn: sqlite3.Connection) -> dict:
    page = conn.execute("PRAGMA page_size").fetchone()[0]
    pages = conn.execute("PRAGMA page_count").fetchone()[0]
    free = conn.execute("PRAGMA freelist_count").fetchone()[0]
    return {"page": page, "size": pages * page, "free": free * page,
            "auto_vacuum": conn.execute("PRAGMA auto_vacuum").fetchone()[0]}


# Scattered pages: found on a 2M-file index on a slow disk (2026-12-07), reading
# the whole media table took 114 s with its pages spread over the file by years
# of scans, 6 s after a VACUUM put them back in order. A disk reads pages that
# follow each other in one go and pays a seek for every jump. So when the
# leaves of the big tables and indexes have mostly come apart, the quiet-time
# compaction rewrites the whole index in order (a full VACUUM) once more.
DEFRAG_BELOW = 0.5           # share of leaf pages that follow the one before
SAMPLE_LEAVES = 2000         # leaves read per table or index (from its start)
DEFRAG_TREES = ("files", "files_root_state", "hashes", "hashes_kind_value", "groups", "group_members",
                "media", "av")


def in_order(conn: sqlite3.Connection) -> float | None:
    """The share of sampled leaf pages of the big tables and indexes that sit
    right after the one before them in the file (1.0 straight after a VACUUM).
    None where SQLite was built without the dbstat table."""
    follow = total = 0
    for name in DEFRAG_TREES:
        try:
            pages = [r[0] for r in conn.execute(
                "SELECT pageno FROM dbstat WHERE name = ? AND pagetype = 'leaf' LIMIT ?", (name, SAMPLE_LEAVES))]
        except sqlite3.OperationalError:
            return None  # no dbstat
        follow += sum(1 for a, b in zip(pages, pages[1:], strict=False) if b == a + 1)
        total += max(0, len(pages) - 1)
    return follow / total if total >= 100 else 1.0  # a small index: nothing worth a rewrite


def plan(st: dict, disk_free: int) -> tuple[str | None, str]:
    """What to do: ``convert`` (the one full VACUUM), ``defragment`` (another
    full VACUUM, when ``st["order"]`` says the pages have come apart),
    ``reclaim`` (incremental steps) or None, with the reason, for the log."""
    used = st["size"] - st["free"]
    need = 2 * used + SPACE_MARGIN
    if st["auto_vacuum"] != 2:
        if disk_free < need:
            return None, (f"needs {need / 1e9:.1f} GB free next to the index for its one full compaction, "
                          f"{disk_free / 1e9:.1f} GB free")
        return "convert", "one full compaction, then a little at a time"
    order = st.get("order")
    if order is not None and order < DEFRAG_BELOW:
        if disk_free < need:
            return None, (f"needs {need / 1e9:.1f} GB free next to the index to put its pages back in order, "
                          f"{disk_free / 1e9:.1f} GB free")
        return "defragment", f"only {order:.0%} of its pages are in order: rewriting it in order"
    if st["free"] >= MIN_FREE_BYTES and st["free"] >= MIN_FREE_SHARE * st["size"]:
        return "reclaim", f"{st['free'] / 1e9:.2f} GB free inside the index"
    return None, "nothing worth giving back"


class Compactor:
    def __init__(self, db_path: Path, in_ram: bool = False):
        self.db_path = Path(db_path)
        self.in_ram = in_ram  # the index kept in RAM (ramindex.py): no seeks, nothing to put in order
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
        with self._lock:
            self._conn = conn
        try:
            st = stats(conn)
            if st["auto_vacuum"] == 2 and not self.in_ram:
                st["order"] = in_order(conn)
            what, why = plan(st, shutil.disk_usage(self.db_path.parent).free)
            if what is None:
                return {"done": None, "why": why, **st}
            started = time.monotonic()
            if what in ("convert", "defragment"):
                log.warning("Compacting the index (%.1f GB, %.1f GB of it free space): %s. Pages keep working; "
                            "a scan or a saved form stops it, and it is tried again later.",
                            st["size"] / 1e9, st["free"] / 1e9, why)
            # One VACUUM can run for an hour on an array disk: say it is still at work.
            with heartbeat.ticking(log, "Compacting the index", detail=self._written):
                ok = self._convert(conn) if what in ("convert", "defragment") else self._reclaim(conn)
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

    def _convert(self, conn: sqlite3.Connection) -> bool:
        # The temporary copy goes to a file next to the index, never to memory
        # (the connections keep temp tables in memory) or the container's /tmp,
        # which lives in Unraid's docker image. The path is deedoop's own setting
        # (SC5: not from a request); quotes are doubled for the SQL string.
        tmp = str(self.db_path.parent.resolve()).replace("'", "''")
        conn.execute(f"PRAGMA temp_store_directory = '{tmp}'")
        conn.execute("PRAGMA temp_store=FILE")
        conn.execute("PRAGMA busy_timeout=2000")  # a writer at work: try again later
        try:
            conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
            conn.execute("VACUUM")
            return True
        except sqlite3.OperationalError as e:
            if self._stop.is_set() or "interrupt" in str(e) or "locked" in str(e) or "busy" in str(e):
                return False
            raise
        finally:
            conn.execute("PRAGMA temp_store=MEMORY")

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
            time.sleep(1)
