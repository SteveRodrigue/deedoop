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

import contextlib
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
    """Setup's numbers: files per disk and per folder, and the Takeout
    downloads found. Setup used to count those on every load, which made
    the page wait seconds on a 1.9M-file index on an array disk."""
    return {"disks": _rows(queries.per_disk(c)),
            "roots": [[k, v] for k, v in queries.root_counts(c).items()],
            "takeout": queries.takeout_found(c)}


def checks(c: sqlite3.Connection) -> dict:
    return {"rows": _rows(queries.same_path_on_two_disks(c)), "errors": _rows(queries.file_errors(c))}


def method_counts(c: sqlite3.Connection) -> dict:
    return {m: list(c.execute("SELECT COUNT(*), COALESCE(SUM(wasted), 0) FROM groups WHERE method = ? "
                              "AND wasted > 0", (m,)).fetchone()) for m in queries.METHODS}


def review(c: sqlite3.Connection) -> dict:
    """The Review tabs' pair counts and the copies you chose not to keep there,
    at the threshold of the time. Each decision keeps them up to date between
    jobs (review_change)."""
    from . import changes, media_similar, similar
    from .engine import similar_threshold

    t = similar_threshold(db.get_settings(c))
    return {"t": t, "photos": similar.counts(c, t), "media": media_similar.counts(c),
            "removals": {"similar": len(changes.review_removals(c, t)),
                         "media_similar": len(media_similar.removals(c))}}


# In the order they are worked out (the Dashboard's first).
COMPUTES = {"dashboard": dashboard, "disks": disks, "method_counts": method_counts, "checks": checks,
            "review": review, "facets": queries.facets}
STEP_NAMES = {"dashboard": "dashboard numbers", "disks": "files per disk", "method_counts": "duplicate tabs",
              "checks": "checks", "review": "Review counts", "facets": "Browse filter lists"}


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


def _patch(conn: sqlite3.Connection, key: str, change) -> None:
    """Change a saved total in place, in one short write. Nothing to change
    before the first job has saved it."""
    with db.Tx(conn):
        row = conn.execute("SELECT value FROM summaries WHERE key = ? AND sig LIKE 'total:%'", (key,)).fetchone()
        if row is None:
            return
        value = json.loads(row[0])
        change(value)
        conn.execute("UPDATE summaries SET value = ? WHERE key = ?", (json.dumps(value, separators=(",", ":")), key))


def _open(decision: str | None) -> int:
    return int(decision is None or decision == "later")


@contextlib.contextmanager
def review_change(conn: sqlite3.Connection, method: str, key: tuple[bytes, bytes] | None, threshold: int = 0):
    """Around a Review decision or its undo on the pair with these keys: the
    saved Review counts follow it, reading only the copies of these two files
    and their pairs, so nothing is counted again. Call the yielded function
    after regrouping: the method's Dashboard and Duplicates numbers follow too."""
    from . import changes, media_similar, similar

    regrouped: list[bool] = []
    if key is None:
        yield lambda: regrouped.append(True)
        if regrouped:
            after_review(conn, method)
        return
    photos = method == "similar"
    # SC5: the table name is one of two fixed strings, the keys are placeholders.
    decision_sql = ("SELECT decision FROM reviews WHERE key_a = ? AND key_b = ?" if photos
                    else "SELECT decision FROM media_reviews WHERE key_a = ? AND key_b = ?")

    def state() -> tuple[str | None, int]:
        row = conn.execute(decision_sql, key).fetchone()
        if photos:
            return (row[0] if row else None), len(changes.review_removals(conn, threshold, only=key))
        return (row[0] if row else None), len(media_similar.removals(conn, only=key))

    if photos:  # every pair counted on the photo tab, whatever its files' state
        n = len(similar.pairs_of_keys(conn, "similar_pairs", similar.FILES_WITH_IDENT, *key, "f.container_id = 0",
                                      "AND p.pdist <= :t", {"t": threshold}))
    else:
        n = len(similar.pairs_of_keys(conn, "media_pairs", media_similar.FILES_WITH_MKEY, *key, "f.state = 'present'"))
    (d0, r0) = state()
    yield lambda: regrouped.append(True)
    (d1, r1) = state()

    def change(v: dict) -> None:
        if photos and v.get("t") != threshold:
            return  # saved at another threshold: the next job counts again
        c = v.get("photos" if photos else "media") or {}
        if c:
            c["open"] = max(0, int(c.get("open") or 0) + n * (_open(d1) - _open(d0)))
            if photos:
                c["later"] = max(0, int(c.get("later") or 0) + n * ((d1 == "later") - (d0 == "later")))
            c["decided"] = max(0, int(c.get("pairs") or 0) - c["open"])
        rm = v.setdefault("removals", {})
        rm[method] = max(0, int(rm.get(method) or 0) + r1 - r0)

    if (d0, r0) != (d1, r1):
        _patch(conn, "review", change)
    if regrouped:
        after_review(conn, method)


def after_review(conn: sqlite3.Connection, method: str) -> None:
    """A Review decision regrouped similar photos or re-encoded media: bring
    that method's numbers on the Dashboard and its Duplicates tab up to date.
    Reads only that method's groups (groups_wasted), never the files."""
    r = conn.execute("SELECT COUNT(*), COALESCE(SUM(wasted), 0), COALESCE(SUM(pending), 0) FROM groups "
                     "WHERE method = ?", (method,)).fetchone()
    w = conn.execute("SELECT COUNT(*), COALESCE(SUM(wasted), 0) FROM groups WHERE method = ? AND wasted > 0",
                     (method,)).fetchone()

    def stats(v: dict) -> None:
        st = v.setdefault("stats", {})
        st[f"{method}_groups"], st[f"{method}_wasted"], st[f"{method}_pending"] = r[0], r[1], r[2]

    def counts(v: dict) -> None:
        v[method] = [w[0], w[1]]

    _patch(conn, "dashboard", stats)
    _patch(conn, "method_counts", counts)
