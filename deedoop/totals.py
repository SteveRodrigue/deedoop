"""Page totals, saved by the jobs that change them.

The Dashboard, Setup's disk counts, the Duplicates tabs and Checks show
totals that read much of the index: seconds when it is in the page cache,
many minutes from an array disk after a restart. They are worked out once,
at the end of each job that changes what they count (a scan, a change, an
undo, a regroup), while that job still has the index in memory, and saved
in the ``summaries`` table. Pages only read them: no page starts a count,
nothing counts in the background, and a click or a restart changes nothing.
"Recount totals" in Setup queues a ``recount`` job for when they look wrong.

Found live (2026-12-06, ~1.9M files on an array disk): counts worked out for
the pages in the background were thrown away by every click, every restart
and every few minutes of a job, and each recount took 19 to 29 minutes of
random reads, so the pages said "being worked out" all day.
"""

from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import dataclass
from typing import Any

from . import db, queries

# Jobs whose end changes what the totals count. A benchmark reads the disks,
# not the index; emptying the quarantine deletes files already gone from it.
WRITES_TOTALS = frozenset({"scan", "regroup", "action", "undo", "recount"})


def _rows(cursor_rows) -> list[dict]:
    return [dict(r) for r in cursor_rows]


def dashboard(c: sqlite3.Connection) -> dict:
    by_cat = _rows(queries.wasted_by_category(c))
    stats = queries.index_stats(c, None, with_total=False)
    stats["total_wasted"] = sum(r["wasted"] or 0 for r in by_cat)  # the same groups, read once
    return {"stats": stats, "by_cat": by_cat}


def disks(c: sqlite3.Connection) -> dict:
    return {"disks": _rows(queries.per_disk(c)),
            "roots": [[k, v] for k, v in queries.root_counts(c).items()]}


def checks(c: sqlite3.Connection) -> dict:
    return {"rows": _rows(queries.same_path_on_two_disks(c)), "errors": _rows(queries.file_errors(c))}


def method_counts(c: sqlite3.Connection) -> dict:
    return {m: list(c.execute("SELECT COUNT(*), COALESCE(SUM(wasted), 0) FROM groups WHERE method = ? "
                              "AND wasted > 0", (m,)).fetchone()) for m in queries.METHODS}


# In the order they are worked out (the Dashboard's first).
COMPUTES = {"dashboard": dashboard, "disks": disks, "method_counts": method_counts, "checks": checks}
STEP_NAMES = {"dashboard": "dashboard numbers", "disks": "files per disk", "method_counts": "duplicate tabs",
              "checks": "checks"}


@dataclass(frozen=True)
class Total:
    """A saved total as a page shows it. Always current as far as the page is
    concerned (``fresh``): it changes when a job ends, not when a page asks."""

    key: str
    value: Any
    at: float | None                # when it was worked out (time.time()); None: never
    job_type: str = ""              # the job that saved it ('' for one saved before 0.36)
    job_id: int | None = None
    fresh: bool = True
    failed: bool = False
    took: float = 0.0
    started: float | None = None

    @property
    def ready(self) -> bool:
        return self.at is not None


def _sig(job_type: str, job_id: int | None) -> str:
    return f"total:{job_type}:{job_id or 0}"


def read(conn: sqlite3.Connection, key: str) -> Total:
    """The saved total ``key``. Numbers saved by an earlier version's page
    counts are shown as they are, dated, until the next job saves new ones."""
    try:
        row = conn.execute("SELECT sig, at, took, value FROM summaries WHERE key = ?", (key,)).fetchone()
    except sqlite3.OperationalError:
        row = None
    if row is None:
        return Total(key, None, None)
    parts = row[0].split(":")
    job_type, job_id = (parts[1], int(parts[2]) or None) if len(parts) == 3 and parts[0] == "total" else ("", None)
    return Total(key, json.loads(row[3]), row[1], job_type, job_id, took=row[2])


def refresh(conn: sqlite3.Connection, job_type: str, job_id: int | None, keys: list[str] | None = None,
            on_step=None) -> dict[str, float]:
    """Work out the totals (all, or ``keys``) and save them, each in its own
    short write. Runs inside the job, after its work. Returns seconds per total."""
    took: dict[str, float] = {}
    for key in keys or list(COMPUTES):
        if on_step is not None:
            on_step(key)
        t0 = time.monotonic()
        value = COMPUTES[key](conn)
        took[key] = time.monotonic() - t0
        with db.Tx(conn):
            conn.execute("INSERT OR REPLACE INTO summaries(key, sig, at, took, value) VALUES (?, ?, ?, ?, ?)",
                         (key, _sig(job_type, job_id), time.time(), took[key],
                          json.dumps(value, separators=(",", ":"))))
    return took
