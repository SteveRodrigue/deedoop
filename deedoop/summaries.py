"""Page summaries that show at once and refresh in the background.

On a big index (two million files on an array disk) the totals, counts and
checks behind some tabs read much of the database: seconds when it is in the
page cache, much longer from a spinning disk while a scan writes. A page asks
for each heavy part here instead of running the query:

- a fresh result comes back at once;
- an outdated one comes back at once too, marked not fresh, while a
  background thread works out the new one (the page says "Updating" and
  fetches itself again with htmx until it is fresh);
- with no result yet, the page shows a placeholder and does the same.

A result is fresh while nothing it depends on has changed: the jobs table
(a scan, a removal or a move started or ended), any change made from the web
UI (every POST), and while a job runs, for ``RUNNING_EVERY`` or four times as
long as it took to work out, whichever is longer. That window is measured from
when the result was worked out, so a count that took 25 minutes while a scan
kept the disk busy is not started again at once (found live: the window used
to move with each count's duration, so every finished count was already
outdated and the counts went round for hours, one at a time).

When a job ends (a scan, a removal), every summary is worked out again right
away and saved in the ``summaries`` table: the numbers are ready before anyone
opens the page, and after a restart pages show the last ones at once (marked
as updating) instead of waiting for the first count. Results worked out for a
page view stay in memory: a GET never writes to the index (SC1).

Small indexes do not notice any of this: a request waits up to ``WAIT``
seconds for the new result, so a count that takes a few milliseconds is shown
straight away and the page never flickers through a placeholder.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import db

log = logging.getLogger("deedoop.summaries")

WAIT = 0.2
"""How long a page waits for a result it does not have yet, in seconds."""
RUNNING_EVERY = 120.0
"""While a job runs, a result is refreshed at most this often (seconds), and
never more often than four times as long as it took to work out."""
WORKERS = 1
"""Background counts at a time. Each one reads much of the index; two at once
on a spinning disk that a scan keeps busy left the pages' own small reads
waiting behind them (seconds for the status bar of a second browser)."""
SLOW_LOG = 30.0
"""A count that takes at least this long (seconds) is noted in the container log."""
TRANSIENT_KEEP = 16
"""Results that depend on what was asked (a plan preview) are kept in memory only, the last few."""

MISSING = None


@dataclass(frozen=True)
class Snap:
    """One heavy part of a page as it can be shown right now."""

    key: str
    value: Any
    at: float | None      # when the value was worked out (time.time())
    fresh: bool
    failed: bool = False  # the last try raised; the page stops asking until the next change
    took: float = 0.0     # how long the shown value took to work out (seconds)
    started: float | None = None  # when the count now running started; None while it waits for the slot

    @property
    def ready(self) -> bool:
        return self.at is not None


@dataclass
class _Entry:
    sig: str
    at: float
    value: Any
    took: float


class Summaries:
    def __init__(self, db_path: Path | str, wait: float | None = None, running_every: float = RUNNING_EVERY,
                 workers: int = WORKERS, running_rev: Callable[[], Any] | None = None):
        self.db_path = db_path
        # Changes when the running job rebuilt the groups: the counts are
        # worked out again then, not up to an hour later at the end of the scan.
        self.running_rev = running_rev
        self.wait = wait
        self.running_every = running_every
        self._boot = uuid.uuid4().hex[:8]  # a restart forgets which web changes were counted
        self._rev = 0
        self._mem: dict[str, _Entry] = {}
        self._transient: OrderedDict[str, _Entry] = OrderedDict()
        self._pending: dict[str, threading.Event] = {}
        self._started: dict[str, float] = {}  # key -> when its count got the slot (time.time())
        self._failed: dict[str, tuple[str, float]] = {}  # key -> signature it failed at, and when
        self._computes: dict[str, Callable[[sqlite3.Connection], Any]] = {}  # saved after each job
        self._save: set[str] = set()
        self._lock = threading.Lock()
        self._slots = threading.Semaphore(workers)

    # -- what a result depends on ---------------------------------------------------

    def changed(self) -> None:
        """Something was changed from the web UI: every result is outdated."""
        with self._lock:
            self._rev += 1

    def signature(self, conn: sqlite3.Connection, key: str = "") -> str:
        """Cheap (the jobs table is small): which data version a result belongs to."""
        return self._state(conn)[0]

    def _state(self, conn: sqlite3.Connection) -> tuple[str, bool]:
        """The signature, and whether a job is running (results then also age out)."""
        top, running, finished = conn.execute(
            "SELECT MAX(id), COALESCE(SUM(state = 'running'), 0), MAX(finished_at) FROM jobs").fetchone()
        sig = f"{self._boot}.{self._rev}:{top}:{finished}"
        if running:
            sig += ":running"
            if self.running_rev is not None:
                sig += f":{self.running_rev()}"
        return sig, bool(running)

    def every(self, took: float) -> float:
        """While a job runs: how long a result that took ``took`` seconds stays fresh."""
        return max(self.running_every, 4 * took)

    def _fresh(self, entry: _Entry | None, sig: str, running: bool) -> bool:
        if entry is None or entry.sig != sig:
            return False
        return not running or time.time() - entry.at < self.every(entry.took)

    def _has_failed(self, key: str, sig: str, running: bool) -> bool:
        """The last try at this signature raised: no endless retries (or page
        refreshes); while a job runs it is tried again after a while."""
        failed = self._failed.get(key)
        if failed is None or failed[0] != sig:
            return False
        return not running or time.time() - failed[1] < self.running_every

    def register(self, key: str, compute: Callable[[sqlite3.Connection], Any]) -> None:
        """A summary to work out and save after every job, even before a page asks for it."""
        with self._lock:
            self._computes[key] = compute

    def job_finished(self) -> None:
        """A job ended (called by the worker after it recorded the outcome):
        work out every summary again now and save it for the next start."""
        self._save_all(only_missing=False)

    def warm(self) -> None:
        """At start: work out and save the summaries that were never saved (an
        index from before they were kept, or no job finished since), so this
        is the only start that shows "Counting" for minutes."""
        self._save_all(only_missing=True)

    def _save_all(self, only_missing: bool) -> threading.Thread:
        """In a thread of its own, one summary after the other in the order they
        were registered (the Dashboard's first), each waiting for the last: the
        one slot is free in between, so a page that needs another count is not
        stuck behind all of them, and the worker can start its next job."""

        def run() -> None:
            c = db.connect(self.db_path)
            try:
                with self._lock:
                    todo = list(self._computes.items())
                saved: set[str] = set()
                if only_missing:
                    if c.execute("SELECT 1 FROM files LIMIT 1").fetchone() is None:
                        return  # nothing indexed yet: every count is instant, nothing to keep
                    try:
                        saved = {r[0] for r in c.execute("SELECT key FROM summaries")}
                    except sqlite3.OperationalError:
                        pass
                for key, compute in todo:
                    if key in saved:
                        continue
                    sig = self.signature(c, key)
                    with self._lock:
                        self._save.add(key)
                    self._refresh(key, compute, sig, True).wait()
            except Exception:
                log.exception("Could not work out the page summaries")
            finally:
                c.close()

        t = threading.Thread(target=run, daemon=True, name="summaries-save")
        t.start()
        return t

    # -- reading ----------------------------------------------------------------------

    def get(self, conn: sqlite3.Connection, key: str, compute: Callable[[sqlite3.Connection], Any],
            persist: bool = True, wait: float | None = None) -> Snap:
        """The result for ``key`` as it can be shown now; starts a refresh if it is outdated.

        ``compute`` gets its own connection in a background thread. With
        ``persist`` its result must survive ``json`` (dicts, lists, numbers,
        strings), since that is how it is kept in the summaries table."""
        if persist:
            with self._lock:
                self._computes.setdefault(key, compute)
        sig, running = self._state(conn)
        entry = self._lookup(conn, key, persist)
        if self._fresh(entry, sig, running):
            return Snap(key, entry.value, entry.at, True, took=entry.took)
        if self._has_failed(key, sig, running):
            return self._snap(key, entry, failed=True)
        done = self._refresh(key, compute, sig, persist)
        wait = (self.wait if self.wait is not None else WAIT) if wait is None else wait
        if wait > 0 and done.wait(wait):
            fresh = self._lookup(conn, key, persist, from_db=False)
            if self._fresh(fresh, sig, running):
                return Snap(key, fresh.value, fresh.at, True, took=fresh.took)
            if self._has_failed(key, sig, running):
                return self._snap(key, entry, failed=True)
        return self._snap(key, entry)

    def _snap(self, key: str, entry: _Entry | None, failed: bool = False) -> Snap:
        """The last result (or none), marked outdated, with when its new count started."""
        with self._lock:
            started = self._started.get(key) if key in self._pending else None
        if entry is None:
            return Snap(key, MISSING, None, False, failed=failed, started=started)
        return Snap(key, entry.value, entry.at, False, failed=failed, took=entry.took, started=started)

    def get_many(self, conn: sqlite3.Connection, parts: list[tuple[str, Callable[[sqlite3.Connection], Any]]],
                 wait: float | None = None) -> list[Snap]:
        """Several results for one page: every refresh starts at once and the page
        waits ``wait`` seconds in all, not that long for each."""
        snaps = [self.get(conn, key, compute, wait=0) for key, compute in parts]
        wait = (self.wait if self.wait is not None else WAIT) if wait is None else wait
        deadline = time.monotonic() + wait
        out = []
        for snap, (key, compute) in zip(snaps, parts, strict=True):
            if not snap.fresh and not snap.failed:
                with self._lock:
                    ev = self._pending.get(key)
                if ev is not None:
                    ev.wait(max(0.0, deadline - time.monotonic()))
                snap = self.get(conn, key, compute, wait=0)
            out.append(snap)
        return out

    def peek(self, conn: sqlite3.Connection, key: str) -> Any:
        """The last result for ``key``, however old, without refreshing it (MISSING if none)."""
        entry = self._lookup(conn, key, True)
        return entry.value if entry else MISSING

    def _lookup(self, conn, key: str, persist: bool, from_db: bool = True) -> _Entry | None:
        with self._lock:
            if not persist:
                entry = self._transient.get(key)
                if entry is not None:
                    self._transient.move_to_end(key)
                return entry
            entry = self._mem.get(key)
        if entry is not None or not from_db:
            return entry
        try:
            row = conn.execute("SELECT sig, at, took, value FROM summaries WHERE key = ?", (key,)).fetchone()
        except sqlite3.OperationalError:
            return None
        if row is None:
            return None
        entry = _Entry(row[0], row[1], json.loads(row[3]), row[2])
        with self._lock:
            self._mem.setdefault(key, entry)
            return self._mem[key]

    # -- working out ----------------------------------------------------------------

    def _refresh(self, key: str, compute, sig: str, persist: bool) -> threading.Event:
        with self._lock:
            ev = self._pending.get(key)
            if ev is not None:
                return ev
            ev = self._pending[key] = threading.Event()
        threading.Thread(target=self._run, args=(key, compute, sig, persist, ev), daemon=True,
                         name=f"summary-{key[:24]}").start()
        return ev

    def _run(self, key: str, compute, sig: str, persist: bool, ev: threading.Event) -> None:
        try:
            with self._slots:
                with self._lock:
                    self._started[key] = time.time()
                c = db.connect(self.db_path)
                try:
                    t0 = time.monotonic()
                    value = compute(c)
                    took = time.monotonic() - t0
                    if took >= SLOW_LOG:  # the container log says what a page was waiting on
                        log.info("Worked out the %s summary in %.0f s", key.split(":")[0], took)
                    entry = _Entry(sig, time.time(), value, took)
                    if persist:
                        text = json.dumps(value, separators=(",", ":"))
                        entry.value = json.loads(text)  # the same types as after a restart
                        with self._lock:
                            save = key in self._save
                            self._save.discard(key)
                        if save:  # after a job only, never for a page view (SC1)
                            # Only a cache: skipped when another job holds the write lock (db.try_write).
                            db.try_write(c, "INSERT OR REPLACE INTO summaries(key, sig, at, took, value) "
                                            "VALUES (?, ?, ?, ?, ?)", (key, sig, entry.at, took, text), wait_ms=2000)
                finally:
                    c.close()
            with self._lock:
                self._failed.pop(key, None)
                if persist:
                    self._mem[key] = entry
                else:
                    self._transient[key] = entry
                    self._transient.move_to_end(key)
                    while len(self._transient) > TRANSIENT_KEEP:
                        self._transient.popitem(last=False)
        except Exception:
            log.exception("Could not work out the %s summary", key.split(":")[0])
            with self._lock:
                self._failed[key] = (sig, time.time())
        finally:
            with self._lock:
                self._pending.pop(key, None)
                self._started.pop(key, None)
            ev.set()


def rows(cursor_rows) -> list[dict]:
    """sqlite rows as plain dicts, for results that are kept as JSON."""
    return [dict(r) for r in cursor_rows]


def view(snaps: list[Snap], ids: list[str]) -> dict:
    """What base.html needs to show the "Updating" hint and fetch the page again
    (htmx, ``hx-select-oob``) into the regions ``ids`` until every part is fresh."""
    pending = [s for s in snaps if not s.fresh and not s.failed]
    shown_at = [s.at for s in snaps if s.at is not None]
    started = [s.started for s in pending if s.started is not None]
    took = max((s.took for s in pending), default=0.0)
    now = time.time()
    # When the count now running should be done, going by how long it took
    # last time: a time to come back, instead of a spinner with no end.
    eta = min(started) + took if started and took >= 60 else None
    return {"updating": bool(pending), "failed": any(s.failed for s in snaps), "ids": ids,
            "since": min(shown_at) if pending and shown_at and all(s.ready for s in pending) else None,
            # What the page is waiting on, so a long count does not look stuck:
            # when the oldest count now running started, whether another one waits
            # for the slot, and how long the slowest of them took last time.
            "started": min(started) if started else None,
            "waiting": any(s.started is None for s in pending),
            "took": took, "now": now, "eta": eta, "late": eta is not None and now > eta}
