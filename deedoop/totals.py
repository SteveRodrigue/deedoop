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
import logging
import sqlite3
import time
from collections import defaultdict
from dataclasses import dataclass
from typing import Any

from . import db, queries

log = logging.getLogger(__name__)

# Jobs whose end changes what the totals count. A benchmark reads the disks,
# not the index; emptying the quarantine deletes files already gone from it.
WRITES_TOTALS = frozenset({"scan", "regroup", "action", "undo", "recount", "prune_root"})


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
    """Groups and wasted space of each method, and of each category of each
    method (the Duplicates category filter)."""
    out: dict = {m: list(c.execute("SELECT COUNT(*), COALESCE(SUM(wasted), 0) FROM groups WHERE method = ? "
                                   "AND wasted > 0", (m,)).fetchone()) for m in queries.METHODS}
    out["by_category"] = {m: _by_category(c, m) for m in queries.METHODS}
    return out


def _by_category(c: sqlite3.Connection, method: str) -> dict[str, list[int]]:
    return {r[0]: [r[1], r[2]] for r in c.execute(
        "SELECT category, COUNT(*), COALESCE(SUM(wasted), 0) FROM groups WHERE method = ? AND wasted > 0 "
        "GROUP BY category", (method,))}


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


# A file is in the quarantine while its journal row is 'done' and names a
# place there (changes._action_row counts one change's the same way).
_IN_QUARANTINE = ("i.status = 'done' AND (i.quarantine != '' OR (a.kind = 'remove' AND i.dst_path != ''))")


def quarantine(c: sqlite3.Connection) -> dict:
    """The Dashboard's "In quarantine": files waiting to be deleted for good,
    and their size. Reads the changes' journal only, never the index of files.
    Each change, Undo and emptying moves it by what it touched
    (:func:`quarantine_change`), so this full count runs only when it was
    never saved and on "Recount totals"."""
    r = c.execute(f"SELECT COUNT(*), COALESCE(SUM(i.size), 0) FROM actions a CROSS JOIN action_items i "  # noqa: S608 - SC5
                  f"ON i.action_id = a.id WHERE {_IN_QUARANTINE}").fetchone()
    return {"files": r[0], "bytes": r[1]}


def _quarantine_of(c: sqlite3.Connection, action_id: int) -> tuple[int, int]:
    """One change's files in the quarantine (its own journal rows, by index)."""
    r = c.execute(f"SELECT COUNT(*), COALESCE(SUM(i.size), 0) FROM actions a CROSS JOIN action_items i "  # noqa: S608 - SC5
                  f"ON i.action_id = a.id WHERE a.id = ? AND {_IN_QUARANTINE}", (action_id,)).fetchone()
    return r[0], r[1]


@contextlib.contextmanager
def quarantine_change(conn: sqlite3.Connection, action_id: int, job_type: str, job_id: int | None):
    """Around a change, Undo or emptying job: moves the saved quarantine total
    by what that change's files did, however the job ends (a stopped job has
    moved some of them too). Before the first save it is counted whole, from
    the journal."""
    before = _quarantine_of(conn, action_id)
    try:
        yield
    finally:
        try:
            after = _quarantine_of(conn, action_id)
            if not read(conn, "quarantine").ready:
                refresh(conn, job_type, job_id, keys=["quarantine"])
            elif after != before:
                def move(v: dict) -> None:
                    v["files"] = max(0, int(v.get("files") or 0) + after[0] - before[0])
                    v["bytes"] = max(0, int(v.get("bytes") or 0) + after[1] - before[1])
                _patch(conn, "quarantine", move, sig=_sig(job_type, job_id))
        except Exception:  # noqa: BLE001 - the job's own outcome stands; Recount totals fixes this one
            log.exception("could not update the quarantine total")


def save_quarantine_if_missing(conn: sqlite3.Connection) -> bool:
    """Once, after an upgrade from a version that did not save it: count the
    quarantine from the journal (the hourly housekeeping calls this; a page
    never does). An empty quarantine is not written: a page shows no total as
    0, and nothing is written to the index while it was not used. True when it
    was saved now."""
    if read(conn, "quarantine").ready or not quarantine(conn)["files"]:
        return False
    refresh(conn, "recount", None, keys=["quarantine"])
    return True


# In the order they are worked out (the Dashboard's first).
COMPUTES = {"dashboard": dashboard, "disks": disks, "method_counts": method_counts, "checks": checks,
            "review": review, "quarantine": quarantine}
STEP_NAMES = {"dashboard": "dashboard numbers", "disks": "files per disk", "method_counts": "duplicate tabs",
              "checks": "checks", "review": "Review counts", "quarantine": "files in quarantine"}
# Moved by the jobs that move files in or out of it (quarantine_change), never
# counted again by a scan or a regroup, which do not touch it.
ONLY_ON_RECOUNT = frozenset({"quarantine"})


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
    if keys is None:
        keys = [k for k in COMPUTES if job_type == "recount" or k not in ONLY_ON_RECOUNT]
    for key in keys:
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


def _patch(conn: sqlite3.Connection, key: str, change, sig: str | None = None) -> None:
    """Change a saved total in place, in one short write. Nothing to change
    before the first job has saved it. With ``sig`` the total is dated as
    saved by that job ("As of Change #20")."""
    with db.Tx(conn):
        row = conn.execute("SELECT value FROM summaries WHERE key = ? AND sig LIKE 'total:%'", (key,)).fetchone()
        if row is None:
            return
        value = json.loads(row[0])
        change(value)
        if sig is None:
            conn.execute("UPDATE summaries SET value = ? WHERE key = ?",
                         (json.dumps(value, separators=(",", ":")), key))
        else:
            conn.execute("UPDATE summaries SET value = ?, sig = ?, at = ? WHERE key = ?",
                         (json.dumps(value, separators=(",", ":")), sig, time.time(), key))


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

    if photos:  # every present loose pair counted on the photo tab
        n = len(similar.pairs_of_keys(conn, "similar_pairs", similar.FILES_WITH_IDENT, *key,
                                      "f.state = 'present' AND f.container_id = 0",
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

    by_cat = _by_category(conn, method)

    def counts(v: dict) -> None:
        v[method] = [w[0], w[1]]
        v.setdefault("by_category", {})[method] = by_cat

    _patch(conn, "dashboard", stats)
    _patch(conn, "method_counts", counts)


# -- after a change ---------------------------------------------------------------
#
# A change (removal, move, hardlink) or its undo touches a known set of files.
# Found live (2026-12-07, ~1.9M files on an array disk): after Change #20 the
# job spent 7 minutes on the Dashboard numbers and over 8 on the files per
# disk, counting the whole index again for a few hundred moved files. Now the
# job reads the touched files and groups before and after, and moves the saved
# totals by the difference.

# Totals a change moves by the difference ("review" too).
AFTER_CHANGE = ("dashboard", "disks", "method_counts", "checks")
AFTER_CHANGE_RECOUNT: list[str] = []  # nothing else to count
DIFF_METHODS = ("exact", "image", "media")  # rebuilt around the touched files; similar ones are recounted


def _chunks(ids, n: int = 400):
    lst = list(ids)
    for i in range(0, len(lst), n):
        yield lst[i:i + n]


def _snapshot(conn: sqlite3.Connection, ids: set[int]) -> dict[int, tuple]:
    """What the totals need to know of each file: its folder and whether that
    folder counts, state, archive, size, error and path."""
    out: dict[int, tuple] = {}
    for chunk in _chunks(ids):
        for r in conn.execute(
            f"""SELECT f.id, f.root_id, r.enabled, r.disk, f.state, f.container_id, f.size, f.error IS NOT NULL,
                       r.share, f.dir, f.name, r.path, f.error
                FROM files f CROSS JOIN roots r ON r.id = f.root_id
                WHERE f.id IN ({','.join('?' * len(chunk))})""", chunk):  # noqa: S608 - SC5: placeholders only
            out[r[0]] = tuple(r[1:])
    return out


def _with_members(conn: sqlite3.Connection, ids: set[int]) -> set[int]:
    """An archive's members (two levels) change state with it."""
    out = set(ids)
    for _ in range(2):
        new: set[int] = set()
        for chunk in _chunks(out):
            new.update(r[0] for r in conn.execute(
                f"SELECT id FROM files WHERE container_id != 0 AND container_id IN ({','.join('?' * len(chunk))})",  # noqa: S608 - SC5: placeholders only
                chunk))
        if new <= out:
            break
        out |= new
    return out


def changed_keys(conn: sqlite3.Connection, exact_keys: set[bytes], image_keys: set[bytes],
                 media_keys: set[bytes] = frozenset()) -> set[bytes]:
    """The exact groups' keys whose groups a change can rebuild, or whose
    files a rebuilt same-photo group holds: those stop or start counting on
    the Dashboard (queries.EFFECTIVE_GROUPS). Worked out once, before, so
    the same groups are read before and after."""
    out = set(exact_keys)
    for kind, keys in (("img_exact", image_keys), ("stream", media_keys)):
        for chunk in _chunks(keys):
            out.update(r[0] for r in conn.execute(
                f"""SELECT hb.value FROM hashes hi CROSS JOIN hashes hb ON hb.file_id = hi.file_id AND hb.kind = 'blake3'
                    WHERE hi.kind = ? AND hi.value IN ({','.join('?' * len(chunk))})""",  # noqa: S608 - SC5
                [kind, *chunk]))
    return out


def changed_groups(conn: sqlite3.Connection, exact_keys: set[bytes], image_keys: set[bytes],
                   media_keys: set[bytes] = frozenset()) -> set[int]:
    """Ids of the exact, same-photo and songs-and-videos groups with these keys now."""
    ids: set[int] = set()
    for method, keys in (("exact", exact_keys), ("image", image_keys), ("media", media_keys)):
        for chunk in _chunks([k.hex() for k in keys]):
            ids.update(r[0] for r in conn.execute(
                f"SELECT id FROM groups WHERE method = ? AND key IN ({','.join('?' * len(chunk))})",  # noqa: S608 - SC5
                [method, *chunk]))
    return ids


def _group_rows(conn: sqlite3.Connection, gids: set[int]) -> list[tuple]:
    """(id, method, category, wasted, file_count, built_at, counts on the Dashboard) of each group."""
    rows: list[tuple] = []
    for chunk in _chunks(gids):
        rows.extend(tuple(r) for r in conn.execute(
            f"""SELECT g.id, g.method, g.category, g.wasted, g.file_count, g.built_at,
                       g.method IN ('image', 'media') OR (g.method = 'exact' AND NOT EXISTS (
                           SELECT 1 FROM group_members m CROSS JOIN group_members m2 ON m2.file_id = m.file_id
                           CROSS JOIN groups gi ON gi.id = m2.group_id AND gi.method IN ('image', 'media')
                           WHERE m.group_id = g.id))
                FROM groups g WHERE g.id IN ({','.join('?' * len(chunk))})""", chunk))  # noqa: S608
    return rows


def _group_sums(rows: list[tuple]) -> dict:
    """The groups' share of every total that counts groups."""
    raw: dict = {m: [0, 0, 0] for m in DIFF_METHODS}                   # wasted > 0: groups, wasted, files
    cat: dict = {m: defaultdict(lambda: [0, 0]) for m in DIFF_METHODS}  # wasted > 0, per category
    eff: dict = defaultdict(lambda: [0, 0])                            # Dashboard: effective groups
    built = 0.0
    for _gid, method, category, wasted, file_count, built_at, effective in rows:
        if method not in raw:
            continue
        if method == "exact":
            built = max(built, built_at or 0)
        if wasted > 0:
            raw[method][0] += 1
            raw[method][1] += wasted
            raw[method][2] += file_count
            cat[method][category][0] += 1
            cat[method][category][1] += wasted
        if effective:
            eff[category][0] += 1
            eff[category][1] += wasted
    return {"raw": raw, "cat": cat, "eff": eff, "built": built}


def _file_sums(snap: dict[int, tuple]) -> dict:
    """The files' share of the totals that count files."""
    per_root: dict = defaultdict(lambda: [0, 0])       # loose present files: count, bytes
    per_disk: dict = defaultdict(lambda: [0, 0])       # the same, enabled folders only
    errors = 0
    for root_id, enabled, disk, state, container_id, size, has_error, *_ in snap.values():
        if state != "present":
            continue
        errors += bool(has_error)
        if container_id == 0:
            per_root[root_id][0] += 1
            per_root[root_id][1] += size
            if enabled:
                per_disk[disk][0] += 1
                per_disk[disk][1] += size
    return {"root": per_root, "disk": per_disk, "errors": errors}


def _same_path(conn: sqlite3.Connection, keys: set[tuple]) -> dict[tuple, dict]:
    """Checks' same-path rows for these (share, folder, name), each looked up
    through the files' path index on every folder of the share."""
    out: dict[tuple, dict] = {}
    for share, d, name in keys:
        r = conn.execute(
            """SELECT r.share, f.dir, f.name, GROUP_CONCAT(r.disk, ', ') AS disks, COUNT(*) AS n,
                      MIN(f.size) AS min_size, MAX(f.size) AS max_size, COUNT(DISTINCT r.disk) AS nd
               FROM roots r CROSS JOIN files f ON f.root_id = r.id AND f.dir = ? AND f.name = ?
               WHERE r.share = ? AND r.enabled = 1 AND f.state = 'present' AND f.container_id = 0""",
            (d, name, share)).fetchone()
        if r is not None and (r["nd"] or 0) > 1:
            out[(share, d, name)] = {k: r[k] for k in ("share", "dir", "name", "disks", "n", "min_size", "max_size")}
    return out


def _media_pairs_of(conn: sqlite3.Connection, ids: set[int]) -> dict[tuple[int, int], int]:
    """The re-encoded pairs Review counts (both files present) that hold one
    of ``ids``, each with 1 when it is still open: through the pair indexes,
    never the whole pair table (millions of rows, minutes cold)."""
    from .media_similar import PAIRS_WITH_DECISION

    out: dict[tuple[int, int], int] = {}
    for col in ("a", "b"):
        for chunk in _chunks(ids):
            for r in conn.execute(f"SELECT a, b, decision FROM ({PAIRS_WITH_DECISION}) "  # noqa: S608 - SC5
                                  f"WHERE {col} IN ({','.join('?' * len(chunk))})", chunk):
                out[(r[0], r[1])] = _open(r[2])
    return out


def _photo_pairs_of(conn: sqlite3.Connection, ids: set[int],
                    threshold: int | None) -> dict[tuple[int, int], tuple[int, int]]:
    """The similar-photo pairs Review counts (both files present and loose)
    that hold one of ``ids``, each with ``(open, later)``: through the pair
    indexes, never the whole pair table."""
    if threshold is None or not ids:
        return {}
    from .similar import PAIRS_WITH_DECISION

    out: dict[tuple[int, int], tuple[int, int]] = {}
    for col in ("a", "b"):
        for chunk in _chunks(ids):
            params = {"t": threshold, **{f"k{i}": v for i, v in enumerate(chunk)}}
            ph = ",".join(f":k{i}" for i in range(len(chunk)))
            for r in conn.execute(f"SELECT a, b, decision FROM ({PAIRS_WITH_DECISION}) "  # noqa: S608 - SC5
                                  f"WHERE {col} IN ({ph})", params):
                out[(r[0], r[1])] = (_open(r[2]), int(r[2] == "later"))
    return out


class ChangeTotals:
    """Follows one change job: ``ChangeTotals(conn, ids)`` before its files are
    touched, :meth:`groups_before` before its groups are rebuilt, and
    :meth:`finish` at the end, which moves the saved totals by the difference."""

    def __init__(self, conn: sqlite3.Connection, file_ids: set[int]):
        from .engine import similar_threshold

        self.ids = _with_members(conn, set(file_ids))
        self.files0 = _snapshot(conn, self.ids)
        self.media0 = _media_pairs_of(conn, self.ids)
        self.photo_t = similar_threshold(db.get_settings(conn))
        self.photos0 = _photo_pairs_of(conn, self.ids, self.photo_t)
        self.group_args: tuple | None = None
        self.groups0: list[tuple] = []

    def groups_before(self, conn: sqlite3.Connection, exact_keys: set[bytes], image_keys: set[bytes],
                      media_keys: set[bytes] | None = None) -> None:
        """The keys of the exact, same-photo and songs-and-videos groups the
        change rebuilds: the same groups are read before and after."""
        media_keys = set(media_keys or ())
        self.group_args = (changed_keys(conn, exact_keys, image_keys, media_keys), set(image_keys), media_keys)
        self.groups0 = _group_rows(conn, changed_groups(conn, *self.group_args))

    def finish(self, conn: sqlite3.Connection, job_type: str, job_id: int | None) -> bool:
        """Move the saved totals; False when one of them was never saved (the
        caller then works them all out)."""
        if not all(read(conn, k).ready for k in (*AFTER_CHANGE, "review")):
            return False
        from . import changes, media_similar
        from .engine import similar_threshold

        t = similar_threshold(db.get_settings(conn))
        if t != self.photo_t or read(conn, "review").value.get("t") != t:
            return False  # saved at another closeness: count again
        files1 = _snapshot(conn, self.ids)
        groups1 = _group_rows(conn, changed_groups(conn, *self.group_args)) if self.group_args else []
        f0, f1 = _file_sums(self.files0), _file_sums(files1)
        g0, g1 = _group_sums(self.groups0), _group_sums(groups1)
        sig = _sig(job_type, job_id)

        def dashboard_(v: dict) -> None:
            st = v.setdefault("stats", {})
            for disk in set(f0["disk"]) | set(f1["disk"]):
                st["files"] = st.get("files", 0) + f1["disk"][disk][0] - f0["disk"][disk][0]
                st["bytes"] = st.get("bytes", 0) + f1["disk"][disk][1] - f0["disk"][disk][1]
            st["errors"] = max(0, st.get("errors", 0) + f1["errors"] - f0["errors"])
            names = {"exact": ("groups", "wasted"), "image": ("image_groups", "image_wasted"),
                     "media": ("media_groups", "media_wasted")}
            for m, (n_key, w_key) in names.items():
                st[n_key] = st.get(n_key, 0) + g1["raw"][m][0] - g0["raw"][m][0]
                st[w_key] = st.get(w_key, 0) + g1["raw"][m][1] - g0["raw"][m][1]
            st["dup_files"] = st.get("dup_files", 0) + g1["raw"]["exact"][2] - g0["raw"]["exact"][2]
            if g1["built"]:
                st["built_at"] = max(st.get("built_at") or 0, g1["built"])
            by_cat = {r["category"]: [r["groups"], r["wasted"] or 0] for r in v.get("by_cat", [])}
            for c in set(g0["eff"]) | set(g1["eff"]):
                cur = by_cat.setdefault(c, [0, 0])
                cur[0] += g1["eff"][c][0] - g0["eff"][c][0]
                cur[1] += g1["eff"][c][1] - g0["eff"][c][1]
            v["by_cat"] = sorted(({"category": c, "groups": n, "wasted": w} for c, (n, w) in by_cat.items() if n > 0),
                                 key=lambda r: -r["wasted"])
            st["total_wasted"] = sum(r["wasted"] for r in v["by_cat"])

        def disks_(v: dict) -> None:
            rows = {r["disk"]: r for r in v.get("disks", [])}
            for disk in set(f0["disk"]) | set(f1["disk"]):
                if disk in rows:  # a disk with no enabled folder is not listed
                    rows[disk]["files"] += f1["disk"][disk][0] - f0["disk"][disk][0]
                    rows[disk]["bytes"] += f1["disk"][disk][1] - f0["disk"][disk][1]
            roots = {int(k): n for k, n in v.get("roots", [])}
            for rid in set(f0["root"]) | set(f1["root"]):
                roots[rid] = roots.get(rid, 0) + f1["root"][rid][0] - f0["root"][rid][0]
            v["roots"] = [[k, n] for k, n in roots.items() if n > 0]

        def method_counts_(v: dict) -> None:
            by = v.setdefault("by_category", {})
            for m in DIFF_METHODS:
                n, w = v.get(m) or [0, 0]
                v[m] = [n + g1["raw"][m][0] - g0["raw"][m][0], w + g1["raw"][m][1] - g0["raw"][m][1]]
                cats = by.setdefault(m, {})
                for c in set(g0["cat"][m]) | set(g1["cat"][m]):
                    cur = cats.setdefault(c, [0, 0])
                    cur[0] += g1["cat"][m][c][0] - g0["cat"][m][c][0]
                    cur[1] += g1["cat"][m][c][1] - g0["cat"][m][c][1]
                by[m] = {c: x for c, x in cats.items() if x[0] > 0}

        def place(s: tuple) -> tuple:
            return s[7], s[8], s[9]  # share, folder, name

        keys = {place(s) for s in (*self.files0.values(), *files1.values()) if s[7] is not None and s[4] == 0}
        fresh = _same_path(conn, keys)
        touched_err = {(s[10], s[8], s[9]) for s in self.files0.values()}
        now_err = [{"root_path": s[10], "dir": s[8], "name": s[9], "error": s[11]} for s in files1.values()
                   if s[3] == "present" and s[6]]

        def checks_(v: dict) -> None:
            rows = [r for r in v.get("rows", []) if (r["share"], r["dir"], r["name"]) not in keys]
            rows = sorted([*rows, *fresh.values()], key=lambda r: (r["share"], r["dir"], r["name"]))
            v["rows"] = rows[:500]
            errs = [r for r in v.get("errors", []) if (r["root_path"], r["dir"], r["name"]) not in touched_err]
            v["errors"] = [*errs, *now_err][:200]

        # Review: both the photo tab and the songs and videos tab count present
        # files only. The copies Review chose to remove are found from the
        # decisions (a few rows), as review() does.
        photos1 = _photo_pairs_of(conn, self.ids, t)
        media1 = _media_pairs_of(conn, self.ids)
        removals = {"similar": len(changes.review_removals(conn, t)),
                    "media_similar": len(media_similar.removals(conn))}

        def review_(v: dict) -> None:
            p = v.get("photos") or {}
            if p:
                p["pairs"] = max(0, int(p.get("pairs") or 0) + len(photos1) - len(self.photos0))
                p["open"] = max(0, int(p.get("open") or 0)
                                 + sum(x[0] for x in photos1.values()) - sum(x[0] for x in self.photos0.values()))
                p["later"] = max(0, int(p.get("later") or 0)
                                  + sum(x[1] for x in photos1.values()) - sum(x[1] for x in self.photos0.values()))
                p["decided"] = max(0, p["pairs"] - p["open"])
            c = v.get("media") or {}
            if c:
                c["pairs"] = max(0, int(c.get("pairs") or 0) + len(media1) - len(self.media0))
                c["open"] = max(0, int(c.get("open") or 0) + sum(media1.values()) - sum(self.media0.values()))
                c["decided"] = max(0, c["pairs"] - c["open"])
            v["removals"] = removals

        for key, change in (("dashboard", dashboard_), ("disks", disks_), ("method_counts", method_counts_),
                            ("checks", checks_), ("review", review_)):
            _patch(conn, key, change, sig=sig)
        for m in ("similar", "media_similar"):  # rebuilt whole when touched; only their groups are read
            after_review(conn, m)
        return True
