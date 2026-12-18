"""Changes to your files (milestone 6): remove duplicates, apply plans, undo.

Nothing here runs until you turn on "Allow changes" in Setup *and* the
container has at least one writable folder under ``/mnt`` (see
``writable.py``: ``/mnt`` stays read-only and the admin adds read/write paths
for chosen folders). Only files inside a writable folder are changed. Every change is confirmed on a screen
first, runs as a job, and is written to a journal (``action_items``) so it
can be checked and undone.

Removals go to a quarantine by default: the file is renamed into
``<base>/.deedoop-quarantine/<action>/…``, where ``<base>`` is the share folder
on the file's disk, or the writable folder when that is deeper, so the
quarantine is always on the same disk and in the same mount. That is a rename, so it is instant, copies nothing, and on Unraid it
creates no new share. Quarantined files are deleted after ``quarantine_days``
or when you empty the quarantine. Direct delete is opt-in and cannot be undone.

Before touching a file deedoop checks, for every file:

* the file is still the one in the index (size and modified time),
* the copy you keep still exists, is a regular file and is not the same file
  (a hardlink),
* a move's destination is still free.

A file that was hashed by the scan and is unchanged (size and date) is
trusted: a move to the quarantine is a rename that reads nothing (two 3 GB
videos took a minute each to read again, found live 2026-12-06). Emptying the
quarantine checks the kept copy the same way (still there, unchanged, at its
old place or where Organize moved it). In **paranoid mode** (Setup, off by
default) both copies are also read again before a delete, a hardlink or
emptying the quarantine: exact duplicates hashed, "same photo, other metadata"
images decoded, "same recording" streams hashed. A quarantined file whose kept
copy fails a check stays in the quarantine (``KEPT_BACK``).

You can also mark every copy of a file for removal ("Mark all for removal" in
Duplicates, "Remove both" in Review) when you want none of them. Those marks
have no kept copy (``keep_id`` NULL), so only the first check applies; the
Changes screen says plainly that no copy will be kept, and quarantine still
lets you undo it.

Anything that fails a check is skipped with the reason, never forced.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import sqlite3
import stat
import time
import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import blake3

from . import config, db, safepath, writable
from .control import Control, Status, Stopped, fmt_bytes
from .hashing import Expected, FileChanged, full_hash
from .scanner import QUARANTINE_DIR

log = logging.getLogger(__name__)

MODES = {
    "quarantine": "Move to quarantine (can be undone)",
    "hardlink": "Replace with a hardlink to the kept copy (exact copies on the same disk; can be undone)",
    "delete": "Delete permanently (cannot be undone)",
}
ITEM_STATUS = {
    "pending": "Waiting",
    "running": "Interrupted (checked again by Resume, Undo or emptying the quarantine)",
    "done": "Done",
    "skipped": "Skipped",
    "failed": "Failed",
    "undone": "Undone",
    "purged": "Deleted from quarantine",
}
KEEPER_RULES = {
    "suggested": "the suggested copy (photos: highest resolution; music and video: most complete tags)",
    "oldest": "the oldest modified copy",
    "newest": "the newest modified copy",
    "shortest": "the copy with the shortest path",
    "path": "a copy whose path contains…",
}


# An item Undo could not put back keeps its quarantined file and this note; the
# automatic purge leaves such a change alone until it is undone or emptied by
# hand (issue #70).
UNDO_FAILED = "undo failed: "
# A quarantined file whose kept copy no longer matches when the quarantine is
# emptied stays there with this note, out of the automatic purge, until you
# undo the change (or the kept copy matches again and you empty it by hand).
KEPT_BACK = "kept in quarantine: "


class ChangeError(RuntimeError):
    pass


# -- the gate -------------------------------------------------------------------


def mnt_writable(mnt: Path) -> bool:
    """True when the container has at least one writable folder under ``mnt``."""
    return writable.current(mnt).any


def gate(conn: sqlite3.Connection, mnt: Path) -> dict:
    s = db.get_settings(conn)
    rw = mnt_writable(mnt)
    wm = writable.current(mnt)
    return {"allowed": bool(s["allow_changes"]), "writable": rw, "open": bool(s["allow_changes"]) and rw,
            "direct_delete": bool(s["allow_direct_delete"]), "quarantine_days": int(s["quarantine_days"] or 0),
            "folders": wm.folders, "broad": rw and wm.broad, "where": wm}


def require_open(conn: sqlite3.Connection, mnt: Path) -> None:
    g = gate(conn, mnt)
    if not g["allowed"]:
        raise ChangeError("Changes are turned off. Turn on “Allow changes” on the Setup screen.")
    if not g["writable"]:
        raise ChangeError("deedoop has no writable folder: /mnt is read-only in the container. Add a read/write "
                          "path for the folders to clean (see Setup, Changes to your files), then try again.")


# -- marks: what you chose to remove ------------------------------------------------


MEMBER_SQL = """
    SELECT m.group_id, f.id, f.size, f.mtime_ns, f.dev, f.inode, f.container_id, f.dir, f.name,
           r.path AS root_path, r.user_path, COALESCE(md.width, av.width) AS width,
           COALESCE(md.height, av.height) AS height, md.taken_at, g.method, av.tags AS tag_count,
           av.kind, av.vcodec, av.acodec, av.bitrate, av.duration AS seconds
    FROM group_members m JOIN groups g ON g.id = m.group_id
    JOIN files f ON f.id = m.file_id JOIN roots r ON r.id = f.root_id
    LEFT JOIN media md ON md.file_id = f.id LEFT JOIN av ON av.file_id = f.id
    WHERE m.group_id IN ({marks}) AND f.state = 'present'
    ORDER BY m.group_id, f.id
"""


def _members(conn: sqlite3.Connection, group_ids: list[int]) -> dict[int, list[sqlite3.Row]]:
    out: dict[int, list[sqlite3.Row]] = {}
    for i in range(0, len(group_ids), 500):
        chunk = group_ids[i:i + 500]
        for r in conn.execute(MEMBER_SQL.format(marks=",".join("?" * len(chunk))), chunk):
            out.setdefault(r["group_id"], []).append(r)
    return out


def _user_path(r) -> str:
    return f"{r['user_path']}/{r['dir']}/{r['name']}" if r["dir"] else f"{r['user_path']}/{r['name']}"


def pick_keeper(members: list, rule: str, text: str = ""):
    """The copy to keep under one of ``KEEPER_RULES``. Only loose files can be kept."""
    from .queries import suggested_rank as keeper_rank

    loose = [m for m in members if not m["container_id"]]
    if not loose:
        return None
    if rule == "oldest":
        return min(loose, key=lambda m: (m["mtime_ns"], _user_path(m)))
    if rule == "newest":
        return max(loose, key=lambda m: (m["mtime_ns"], _user_path(m)))
    if rule == "shortest":
        return min(loose, key=lambda m: (len(_user_path(m)), _user_path(m)))
    if rule == "path":
        hits = [m for m in loose if text and text.lower() in _user_path(m).lower()]
        return max(hits, key=keeper_rank) if hits else None
    return max(loose, key=keeper_rank)


def _mark(conn: sqlite3.Connection, members: list, keeper, method: str) -> int:
    """Mark every other loose copy in a group for removal, keeping ``keeper``."""
    now = time.time()
    conn.execute("DELETE FROM marks WHERE file_id = ?", (keeper["id"],))  # you keep it now
    n = 0
    for m in members:
        if m["id"] == keeper["id"] or m["container_id"]:
            continue
        if (m["dev"], m["inode"]) == (keeper["dev"], keeper["inode"]):
            continue  # a hardlink of the kept copy: removing it frees nothing
        if conn.execute("SELECT 1 FROM marks WHERE keep_id = ?", (m["id"],)).fetchone():
            continue  # it is the kept copy of another mark
        conn.execute("INSERT OR REPLACE INTO marks(file_id, keep_id, method, marked_at, size) VALUES (?, ?, ?, ?, ?)",
                     (m["id"], keeper["id"], method, now, m["size"]))
        n += 1
    return n


def _clear_members(conn: sqlite3.Connection, members: list) -> None:
    """Drop the marks of a group's copies (SC5: ``?`` for every value, issue #93)."""
    conn.executemany("DELETE FROM marks WHERE file_id = ?", [(m["id"],) for m in members])


def mark_group(conn: sqlite3.Connection, group_id: int, keep_id: int) -> int:
    members = _members(conn, [group_id]).get(group_id, [])
    keeper = next((m for m in members if m["id"] == keep_id and not m["container_id"]), None)
    if keeper is None:
        return 0
    with db.Tx(conn):
        _clear_members(conn, members)
        return _mark(conn, members, keeper, members[0]["method"])


class GroupChanged(ChangeError):
    """The group's copies are not the ones the page showed."""


def mark_group_all(conn: sqlite3.Connection, group_id: int, shown: set[int]) -> int:
    """Mark every loose copy in a group for removal, keeping none. Copies inside
    archives cannot be removed on their own, so they stay.

    ``shown`` is the loose copies the page listed. Group ids are given out again
    when groups are rebuilt, and nothing here is kept to cross-check, so a page
    loaded before a rebuild could otherwise mark another group's files: if the
    copies differ, nothing is marked (issue #75)."""
    members = _members(conn, [group_id]).get(group_id, [])
    if {m["id"] for m in members if not m["container_id"]} != shown:
        raise GroupChanged("This group changed since the page was loaded, so nothing was marked. "
                           "Look at it again before marking.")
    now = time.time()
    method = members[0]["method"]
    with db.Tx(conn):
        _clear_members(conn, members)
        n = 0
        for m in members:
            if m["container_id"]:
                continue
            conn.execute("INSERT OR REPLACE INTO marks(file_id, keep_id, method, marked_at, size) "
                         "VALUES (?, NULL, ?, ?, ?)", (m["id"], method, now, m["size"]))
            n += 1
    return n


def unmark_group(conn: sqlite3.Connection, group_id: int) -> None:
    with db.Tx(conn):
        conn.execute("DELETE FROM marks WHERE file_id IN (SELECT file_id FROM group_members WHERE group_id = ?)",
                     (group_id,))


def mark_groups(conn: sqlite3.Connection, group_ids: list[int], rule: str, text: str = "") -> dict:
    """Mark many groups at once with one keeper rule. Groups where the rule
    finds no copy to keep are left alone."""
    marked = kept = left = 0
    # A few hundred groups a transaction: a rule over every group of a large
    # index never holds the write lock for long (issue #82).
    for i in range(0, len(group_ids), MARK_BATCH):
        groups = _members(conn, group_ids[i:i + MARK_BATCH])
        with db.Tx(conn):
            for _gid, members in groups.items():
                if members[0]["method"] in ("similar", "media_similar"):
                    left += 1
                    continue  # similar photos, songs and videos are decided one by one in Review
                keeper = pick_keeper(members, rule, text)
                if keeper is None:
                    left += 1
                    continue
                _clear_members(conn, members)
                n = _mark(conn, members, keeper, members[0]["method"])
                marked += n
                kept += 1 if n else 0
    return {"files": marked, "groups": kept, "left": left}


MARK_BATCH = 500


def review_removals(conn: sqlite3.Connection, threshold: int,
                    only: tuple[bytes, bytes] | None = None) -> list[tuple[int, int | None]]:
    """(remove, keep) pairs from "Keep left" / "Keep right" decisions in Review,
    and (remove, None) for both photos of a "Remove both" decision."""
    from .similar import FILES_WITH_IDENT, removals_from_decisions

    return removals_from_decisions(conn, "reviews", "similar_pairs", FILES_WITH_IDENT,
                                   "f.state = 'present' AND f.container_id = 0", "AND p.pdist <= :t",
                                   {"t": threshold}, only=only)


def all_review_removals(conn: sqlite3.Connection, settings: dict, threshold: int) -> list[tuple[int, int | None, str]]:
    """(remove, keep, method) from Review: similar photos and, with milestone 8,
    re-encoded songs and videos, each while its matching is on."""
    out: list[tuple[int, int | None, str]] = []
    if settings.get("similar_matching"):
        out += [(rm, keep, "similar") for rm, keep in review_removals(conn, threshold)]
    from . import scanners

    if "media_similar" in scanners.methods(settings):
        from .media_similar import removals

        out += [(rm, keep, "media_similar") for rm, keep in removals(conn)]
    return out


def mark_reviewed(conn: sqlite3.Connection, threshold: int, settings: dict | None = None) -> int:
    settings = settings or {"similar_matching": True}
    pairs = all_review_removals(conn, settings, threshold)
    keepers = {k for _, k, _ in pairs if k is not None}
    kept_by = {rm: k for rm, k, _ in pairs if k is not None}
    now = time.time()
    n = 0
    done: set[int] = set()
    with db.Tx(conn):
        for rm, keep, method in pairs:
            if rm in keepers or rm in done:
                continue  # kept in another decision: never remove a copy you chose to keep
            if keep is None and rm in kept_by:
                continue  # "Keep left/right" elsewhere names a copy to keep for it: that mark wins
            if keep is not None:
                conn.execute("DELETE FROM marks WHERE file_id = ?", (keep,))
            conn.execute("INSERT OR REPLACE INTO marks(file_id, keep_id, method, marked_at, size) "
                         "VALUES (?, ?, ?, ?, COALESCE((SELECT size FROM files WHERE id = ?), 0))",
                         (rm, keep, method, now, rm))
            done.add(rm)
            n += 1
    return n


def clear_marks(conn: sqlite3.Connection, file_ids: list[int] | None = None) -> None:
    with db.Tx(conn):
        if file_ids is None:
            conn.execute("DELETE FROM marks")
        else:
            conn.executemany("DELETE FROM marks WHERE file_id = ?", [(i,) for i in file_ids])


MARKED_SQL = """
    SELECT mk.file_id, mk.keep_id, mk.method, mk.marked_at,
           f.size, f.mtime_ns, f.dir, f.name, f.ext, f.dev, f.state, r.disk, r.path AS root_path, r.user_path,
           k.size AS keep_size, k.mtime_ns AS keep_mtime, k.dir AS keep_dir, k.name AS keep_name, k.dev AS keep_dev,
           k.state AS keep_state, kr.path AS keep_root, kr.user_path AS keep_user, kr.disk AS keep_disk
    FROM marks mk CROSS JOIN files f ON f.id = mk.file_id JOIN roots r ON r.id = f.root_id
    LEFT JOIN files k ON k.id = mk.keep_id LEFT JOIN roots kr ON kr.id = k.root_id
"""
# CROSS JOIN: the marks first. Without ANALYZE, a filter on f.state let SQLite
# walk every file (files_size) and probe marks for each: minutes on a
# two-million-file index for 53 marks (found live, 2026-12-06).


def _join(base: str, d: str, n: str) -> str:
    return f"{base}/{d}/{n}" if d else f"{base}/{n}"


def marked(conn: sqlite3.Connection, limit: int = 0, offset: int = 0,
           wm: writable.WritableMap | None = None) -> list[dict]:
    """The marked copies; with ``wm``, each says why it would be skipped ("" if not)."""
    cache: dict = {}
    # biggest first, from marks_size: sorting by the files' own size read every marked file
    q = MARKED_SQL + " ORDER BY mk.size DESC, mk.file_id" + (f" LIMIT {int(limit)} OFFSET {int(offset)}" if limit else "")
    out = []
    for r in conn.execute(q):
        out.append({
            "file_id": r["file_id"], "keep_id": r["keep_id"], "method": r["method"], "size": r["size"],
            "ext": r["ext"], "disk": r["disk"], "keep_disk": r["keep_disk"],
            "path": _join(r["root_path"], r["dir"], r["name"]), "user": _join(r["user_path"], r["dir"], r["name"]),
            "keep_path": _join(r["keep_root"], r["keep_dir"], r["keep_name"]) if r["keep_id"] else "",
            "keep_user": _join(r["keep_user"], r["keep_dir"], r["keep_name"]) if r["keep_id"] else "",
            "same_disk": r["dev"] == r["keep_dev"],
            # no copy kept ("Mark all for removal", "Remove both"): only this file must still be there
            "ok": r["state"] == "present" and (r["keep_id"] is None or r["keep_state"] == "present"),
        })
        if wm is not None:
            out[-1]["why"] = removal_skip(wm, "quarantine", out[-1]["path"], out[-1]["keep_path"], cache)
    return out


def marks_summary(conn: sqlite3.Connection) -> dict:
    r = conn.execute("""SELECT COUNT(*) AS n, COALESCE(SUM(mk.size), 0) AS bytes,
                               SUM(mk.method = 'exact') AS exact, SUM(mk.method = 'image') AS image,
                               SUM(mk.method = 'similar') AS similar, SUM(mk.method = 'media') AS media,
                               SUM(mk.method = 'media_similar') AS media_similar,
                               SUM(mk.keep_id IS NULL) AS no_keep,
                               COALESCE(SUM(CASE WHEN mk.keep_id IS NULL THEN mk.size END), 0) AS no_keep_bytes
                        FROM marks mk""").fetchone()
    return {"files": r["n"], "bytes": r["bytes"], "exact": r["exact"] or 0, "image": r["image"] or 0,
            "similar": r["similar"] or 0, "media": r["media"] or 0, "media_similar": r["media_similar"] or 0,
            "no_keep": r["no_keep"] or 0, "no_keep_bytes": r["no_keep_bytes"] or 0}


def marked_in_groups(conn: sqlite3.Connection, group_ids: list[int]) -> dict[int, set[int]]:
    """Per group, the member file ids marked for removal (for the Duplicates page)."""
    if not group_ids:
        return {}
    out: dict[int, set[int]] = {}
    marks = ",".join("?" * len(group_ids))
    for r in conn.execute(f"SELECT gm.group_id, mk.file_id FROM group_members gm JOIN marks mk ON mk.file_id = gm.file_id "
                          f"WHERE gm.group_id IN ({marks})", group_ids):
        out.setdefault(r[0], set()).add(r[1])
    return out


# -- actions ------------------------------------------------------------------------


def _qpath(root_path: str, action_id: int, d: str, n: str, wm: writable.WritableMap | None = None) -> str:
    """Where a file goes in the quarantine: under the share folder on its disk,
    or under the writable folder when that is deeper (a subfolder was made
    writable), so the move is always a rename inside one mount (SC2)."""
    base = root_path
    if wm is not None:
        folder = wm.folder_of(_join(root_path, d, n))
        if folder and len(folder) > len(root_path) and folder.startswith(root_path.rstrip("/") + "/"):
            base = folder
            d = _join(root_path, d, n)[len(folder) + 1:].rpartition("/")[0]
    return _join(f"{base}/{QUARANTINE_DIR}/{action_id}", d, n)


def _parent_writable(path: str, cache: dict) -> bool:
    d = os.path.dirname(path)
    if d not in cache:
        cache[d] = os.access(d, os.W_OK | os.X_OK)
    return cache[d]


SKIP_OUTSIDE = "outside the writable folders"
SKIP_HARDLINK = "a hardlink needs the kept copy in the same writable folder"
SKIP_PERMS = "its folder is not writable by deedoop's user (nobody, 99:100)"


def removal_skip(wm: writable.WritableMap, mode: str, src: str, keep: str, cache: dict | None = None) -> str:
    """Why a marked copy cannot be removed in ``mode``, or "" when it can."""
    if not wm.writable(src):
        return SKIP_OUTSIDE
    if mode == "hardlink" and not wm.same_folder(src, keep):
        return SKIP_HARDLINK
    if not _parent_writable(src, {} if cache is None else cache):
        return SKIP_PERMS
    return ""


# The Changes page's folder checks (issue #79), kept for a few minutes: each
# view used to look at every marked copy's folder on the array again, which
# can wake a spun-down disk. The removal itself always checks afresh.
_PREVIEW_PERMS: dict = {}
_PREVIEW_PERMS_AT = [0.0]
PREVIEW_PERMS_FOR = 600.0  # seconds
PREVIEW_PERMS_MAX = 50_000  # folders kept at most (a few MB)


def _preview_perms() -> dict:
    now = time.monotonic()
    if now - _PREVIEW_PERMS_AT[0] > PREVIEW_PERMS_FOR or len(_PREVIEW_PERMS) > PREVIEW_PERMS_MAX:
        _PREVIEW_PERMS.clear()
        _PREVIEW_PERMS_AT[0] = now
    return _PREVIEW_PERMS


def removal_preview(conn: sqlite3.Connection, mnt: Path, mode: str = "quarantine") -> dict:
    """What a removal in ``mode`` would skip before it starts, by reason."""
    wm = writable.current(mnt)
    cache = _preview_perms()
    skips: dict[str, list] = {}
    n = 0
    for r in conn.execute(MARKED_SQL + " WHERE f.state = 'present' AND f.container_id = 0"):
        n += 1
        why = removal_skip(wm, mode, _join(r["root_path"], r["dir"], r["name"]),
                           _join(r["keep_root"], r["keep_dir"], r["keep_name"]) if r["keep_id"] else "", cache)
        if why:
            skips.setdefault(why, []).append(r["size"])
    return {"files": n, "skips": {k: {"files": len(v), "bytes": sum(v)} for k, v in skips.items()},
            "skipped": sum(len(v) for v in skips.values())}


SKIP_KEPT_ELSEWHERE = "another change that is still waiting keeps this copy"
SKIP_KEEP_GOING = "the copy to keep is being removed by another change that is still waiting"
SKIP_ARCHIVE_NEEDS = "an archive waiting to be removed counts on this copy"
SKIP_QUEUED = "already in a change that is still waiting"

# Removal items not done yet, in changes that have not ended (issue #64). A
# change keeps no marks once it is queued, so without this a later change could
# remove the copy an earlier one, still waiting behind a scan, counts on.
_WAITING_SQL = """
    SELECT i.action_id, i.file_id, i.keep_id, i.method FROM action_items i JOIN actions a ON a.id = i.action_id
    WHERE i.status = 'pending' AND a.kind = 'remove' AND a.state IN ('queued', 'running')
"""


@dataclass
class Waiting:
    removing: set[int]
    """Files a waiting change will remove."""
    kept: set[int]
    """Files a waiting change keeps (the other copy of what it removes)."""
    archives: set[int]
    """Archive files a waiting change will remove."""


def waiting(conn: sqlite3.Connection, other_than: int | None = None) -> Waiting:
    """What the removals still waiting (queued, running or interrupted) will
    remove and keep, leaving out the change ``other_than``."""
    w = Waiting(set(), set(), set())
    for r in conn.execute(_WAITING_SQL):
        if r["action_id"] == other_than:
            continue
        w.removing.add(r["file_id"])
        if r["keep_id"] is not None:
            w.kept.add(r["keep_id"])
        if r["method"] in ARCHIVE_METHODS:
            w.archives.add(r["file_id"])
    return w


def _archive_needs(conn: sqlite3.Connection, archives: set[int], file_ids: list[int]) -> set[int]:
    """Of ``file_ids``, the loose files whose content (byte for byte, or the same
    photo) is inside one of ``archives``: an archive removal checks them again
    just before it runs, but only if they are still there."""
    if not archives or not file_ids:
        return set()
    from .archive_index import LEAF_MEMBERS_OF_TOP

    need: set[int] = set()
    for aid in archives:
        for i in range(0, len(file_ids), 500):
            chunk = file_ids[i:i + 500]
            names = ",".join(f":f{j}" for j in range(len(chunk)))  # SC5: placeholders only
            params = {f"f{j}": v for j, v in enumerate(chunk)} | {"top": aid}
            need.update(r[0] for r in conn.execute(
                f"""SELECT DISTINCT h.file_id FROM hashes h
                    WHERE h.file_id IN ({names}) AND h.kind IN ('blake3', 'img_exact')
                      AND EXISTS (SELECT 1 FROM files m JOIN hashes hm ON hm.file_id = m.id
                                  WHERE hm.kind = h.kind AND hm.value = h.value AND {LEAF_MEMBERS_OF_TOP})""",  # noqa: S608
                params))
    return need


def _new_action(conn, kind: str, mode: str, label: str, plan_id: int | None = None) -> int:
    return conn.execute("INSERT INTO actions(kind, mode, label, plan_id, created_at) VALUES (?, ?, ?, ?, ?)",
                        (kind, mode, label, plan_id, time.time())).lastrowid


def create_removal(conn: sqlite3.Connection, mnt: Path, mode: str, file_ids: list[int] | None = None) -> int:
    """Turn the marks (or some of them) into a confirmed removal job."""
    require_open(conn, mnt)
    if mode not in MODES:
        raise ChangeError("Unknown mode")
    if mode == "delete" and not db.get_settings(conn)["allow_direct_delete"]:
        raise ChangeError("Direct delete is turned off on the Setup screen.")
    rows = conn.execute(MARKED_SQL + " WHERE f.state = 'present' AND f.container_id = 0 "
                        "AND (mk.keep_id IS NULL OR (k.state = 'present' AND k.container_id = 0)) "
                        "ORDER BY f.size DESC, mk.file_id").fetchall()
    if file_ids is not None:
        wanted = set(file_ids)
        rows = [r for r in rows if r["file_id"] in wanted]
    removing = {r["file_id"] for r in rows}
    rows = [r for r in rows if r["keep_id"] not in removing]  # never remove a kept copy
    if not rows:
        raise ChangeError("Nothing is marked for removal.")
    # Changes still waiting in the queue count too (issue #64): never remove a copy
    # one of them keeps or an archive one of them removes counts on, nor a copy
    # whose kept copy one of them removes. Those stay marked for later.
    w = waiting(conn)
    risky = [r["file_id"] for r in rows if r["keep_id"] is None or r["method"] != "exact"]
    needed = _archive_needs(conn, w.archives, risky)
    # Only copies inside a writable folder; the rest stay marked (SC2).
    wm, cache, left = writable.current(mnt), {}, {}
    ok = []
    for r in rows:
        if r["file_id"] in w.removing:
            why = SKIP_QUEUED
        elif r["file_id"] in w.kept:
            why = SKIP_KEPT_ELSEWHERE
        elif r["keep_id"] is not None and r["keep_id"] in w.removing:
            why = SKIP_KEEP_GOING
        elif r["file_id"] in needed:
            why = SKIP_ARCHIVE_NEEDS
        else:
            why = removal_skip(wm, mode, _join(r["root_path"], r["dir"], r["name"]),
                               _join(r["keep_root"], r["keep_dir"], r["keep_name"]) if r["keep_id"] else "", cache)
        if why:
            left[why] = left.get(why, 0) + 1
        else:
            ok.append(r)
    if not ok:
        raise ChangeError("None of the marked copies can be changed: " +
                          "; ".join(f"{n:,} {why}" for why, n in left.items()) + ".")
    rows = ok
    n = len(rows)
    with db.Tx(conn):
        aid = _new_action(conn, "remove", mode, f"Remove {n:,} {'copy' if n == 1 else 'copies'}")
        conn.executemany(
            """INSERT INTO action_items(action_id, seq, file_id, keep_id, method, src_path, src_user, dst_path,
                   keep_path, size, mtime_ns, keep_size, keep_mtime) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            [(aid, i, r["file_id"], r["keep_id"], r["method"], _join(r["root_path"], r["dir"], r["name"]),
              _join(r["user_path"], r["dir"], r["name"]),
              "" if mode == "delete" else _qpath(r["root_path"], aid, r["dir"], r["name"], wm),
              _join(r["keep_root"], r["keep_dir"], r["keep_name"]) if r["keep_id"] else "", r["size"], r["mtime_ns"],
              r["keep_size"],
              r["keep_mtime"]) for i, r in enumerate(rows)])
        conn.executemany("DELETE FROM marks WHERE file_id = ?", [(r["file_id"],) for r in rows])
        _enqueue(conn, aid, "action")
    return aid


ARCHIVE_METHODS = {"archive_exact": "exact", "archive_similar": "similar"}


def covered_archives(conn: sqlite3.Connection, level: str, threshold: int | None,
                     file_ids: list[int] | None = None, live: bool = True) -> list[dict]:
    """Archive files (each part of a Takeout on its own) that reach ``level``,
    from the coverage counts saved after every scan, change and match-closeness
    change: the same counts the Archives tab shows.

    Working every member out again here read the whole index on a big array
    (every member of every archive, a few random reads each) and kept the
    removal page from loading. The full check, member by member and on disk,
    runs anyway just before each archive is removed (uncovered_member). Only a
    similar photo is checked here member by member, and only in the archives
    that hold one: it counts once Review kept the loose copy (issue #66), which
    the saved counts do not say.

    ``live=False`` skips that check too (the removal page and its button): on a
    big Takeout it read every member of every part again, minutes on an array
    disk, before the page showed anything. The removal job checks each Takeout
    as a whole before it removes any part of it (_set_uncovered)."""
    from .archive_index import level_of, live_coverage, reaches, unreviewed_similar

    rows = conn.execute(
        """SELECT a.file_id, a.takeout_set, a.kind, a.error, a.unstored, a.members AS entries, a.media_members,
                  a.cov_exact, a.cov_image, a.cov_similar, f.size, f.mtime_ns, f.dir, f.name, r.disk,
                  r.path AS root_path, r.user_path
           FROM archives a CROSS JOIN files f ON f.id = a.file_id JOIN roots r ON r.id = f.root_id
           WHERE f.state = 'present' AND f.container_id = 0 AND r.enabled = 1
           ORDER BY r.user_path, f.dir, f.name""").fetchall()
    # CROSS JOIN: start from the few archives, not from every file (files_size trap).
    if file_ids is not None:
        wanted = set(file_ids)
        rows = [r for r in rows if r["file_id"] in wanted]
    sets: dict[str, list[dict]] = {}
    for r in rows:
        counts = {"exact": r["cov_exact"] or 0, "image": r["cov_image"] or 0,
                  "similar": (r["cov_similar"] or 0) if level == "similar" and threshold is not None else 0}
        members = r["media_members"] or 0
        # As in live_coverage: files inside the index could not hold were never
        # compared (issue #65); a tar or 7z indexed before they were counted waits.
        error = bool(r["error"] or (r["unstored"] or 0) > 0 or (r["unstored"] is None and r["kind"] != "zip"))
        part_level = level_of(counts, members, 1 if error else 0)
        if live and part_level == "similar" and counts["similar"]:
            cov = live_coverage(conn, r["file_id"], threshold)
            if cov["level"] != "similar" or unreviewed_similar(conn, cov["rows"], threshold):
                part_level = None  # a similar photo nobody chose in Review (issue #66), or no longer on disk
        sets.setdefault(r["takeout_set"] or f"file:{r['file_id']}", []).append(
            {**{k: r[k] for k in ("file_id", "takeout_set", "size", "mtime_ns", "dir", "name", "disk", "root_path",
                                  "user_path")},
             "level": part_level, "members": members, "counts": counts, "error": error,
             # Google's JSON files in a Takeout part are not counted (archive_index.not_counted)
             "json_files": max(0, (r["entries"] or 0) - members) if r["takeout_set"] else 0,
             "path": _join(r["root_path"], r["dir"], r["name"]), "user": _join(r["user_path"], r["dir"], r["name"])})
    out = []
    for parts in sets.values():
        # A Takeout is removed as a whole or not at all. A part that holds only
        # Google's JSON files (no file to compare) goes with the rest of its set.
        if not any(p["members"] for p in parts):
            continue
        if all(not p["error"] and (reaches(p["level"], level) or (p["takeout_set"] and not p["members"]))
               for p in parts):
            out += parts
    return out


def create_archive_removal(conn: sqlite3.Connection, mnt: Path, mode: str, level: str, threshold: int | None,
                           file_ids: list[int] | None = None) -> int:
    """Remove whole archives whose every file is already on disk at ``level``.
    Each archive is checked again just before it is removed (run_action)."""
    require_open(conn, mnt)
    if mode not in ("quarantine", "delete"):
        raise ChangeError("Archives go to the quarantine or are deleted; they cannot become hardlinks.")
    if mode == "delete" and not db.get_settings(conn)["allow_direct_delete"]:
        raise ChangeError("Direct delete is turned off on the Setup screen.")
    if level not in ARCHIVE_METHODS.values():
        raise ChangeError("Unknown coverage level")
    if level == "similar" and threshold is None:
        raise ChangeError("Similar photo matching is off, so only archives at 100% exact can be removed.")
    # Saved counts only: the job checks every part, and a Takeout as a whole (_set_uncovered).
    rows = covered_archives(conn, level, threshold, file_ids, live=False)
    if not rows:
        raise ChangeError("No archive is fully on your disks at that level any more.")
    wm, cache = writable.current(mnt), {}  # only archives inside a writable folder (SC2)
    rows = [r for r in rows if wm.writable(r["path"]) and _parent_writable(r["path"], cache)]
    if not rows:
        raise ChangeError("None of these archives can be changed: they are outside the writable folders.")
    method = next(k for k, v in ARCHIVE_METHODS.items() if v == level)
    n = len(rows)
    with db.Tx(conn):
        aid = _new_action(conn, "remove", mode, f"Remove {n:,} {'archive' if n == 1 else 'archives'} "
                          f"({'100% exact' if level == 'exact' else '100% exact or similar'})")
        conn.executemany(
            """INSERT INTO action_items(action_id, seq, file_id, keep_id, method, src_path, src_user, dst_path,
                   size, mtime_ns) VALUES (?, ?, ?, NULL, ?, ?, ?, ?, ?, ?)""",
            [(aid, i, r["file_id"], method, r["path"], r["user"],
              "" if mode == "delete" else _qpath(r["root_path"], aid, r["dir"], r["name"], wm),
              r["size"], r["mtime_ns"]) for i, r in enumerate(rows)])
        _enqueue(conn, aid, "action")
    return aid


def _set_members_state(conn, archive_id: int, state: str) -> None:
    """An archive's members (and those of archives inside it) follow it."""
    # "container_id != 0" lets SQLite use the members-only index (else a full table read).
    conn.execute("UPDATE files SET state = ? WHERE container_id != 0 AND container_id IN "
                 "(SELECT ? UNION ALL SELECT id FROM files WHERE container_id = ? AND container_id != 0)",
                 (state, archive_id, archive_id))


def create_move(conn: sqlite3.Connection, mnt: Path, plan_id: int) -> int:
    """Apply a saved plan: every item that would move, still unchanged."""
    from . import plans

    require_open(conn, mnt)
    plans.recheck(conn, plan_id)
    p = plans.get_plan(conn, plan_id)
    if p is None:
        raise ChangeError("No such plan")
    rows = conn.execute(
        """SELECT pi.*, f.dir, f.name, r.path AS root_path FROM plan_items pi
           JOIN files f ON f.id = pi.file_id JOIN roots r ON r.id = f.root_id
           WHERE pi.plan_id = ? AND pi.stale = 0 AND pi.status IN ('move', 'renamed', 'copy')
           ORDER BY pi.src_user""", (plan_id,)).fetchall()
    if not rows:
        raise ChangeError("Nothing in this plan can be moved: no file would move, or all of them changed.")
    # Both ends must be in a writable folder; between two folders (two mounts,
    # even on one disk) a rename is impossible, so the file is copied (SC2).
    wm = writable.current(mnt)
    rows = [dict(r) for r in rows if wm.writable(r["src_path"]) and wm.writable(r["dst_path"])]
    if not rows:
        raise ChangeError("Nothing in this plan can be moved: the files or their destinations are outside the "
                          "writable folders.")
    for r in rows:
        if r["status"] != "copy" and not wm.same_folder(r["src_path"], r["dst_path"]):
            r["status"] = "copy"
    with db.Tx(conn):
        aid = _new_action(conn, "move", "move", f"Apply plan “{p['name']}”", plan_id)
        conn.executemany(
            """INSERT INTO action_items(action_id, seq, file_id, src_path, src_user, dst_path, dst_user, quarantine,
                   size, mtime_ns, note) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            [(aid, i, r["file_id"], r["src_path"], r["src_user"], r["dst_path"], r["dst_user"],
              _qpath(r["root_path"], aid, r["dir"], r["name"], wm) if r["status"] == "copy" else "",
              r["size"], r["mtime_ns"], "copy" if r["status"] == "copy" else "") for i, r in enumerate(rows)])
        _enqueue(conn, aid, "action")
    return aid


def _enqueue(conn, action_id: int, job_type: str, seqs: list[int] | None = None) -> int:
    params: dict = {"action_id": action_id}
    if seqs is not None:
        params["seqs"] = seqs
    jid = conn.execute("INSERT INTO jobs(type, params, created_at) VALUES (?, ?, ?)",
                       (job_type, json.dumps(params), time.time())).lastrowid
    if job_type == "action":
        conn.execute("UPDATE actions SET job_id = ? WHERE id = ?", (jid, action_id))
    return jid


_ACTION_JOBS = """SELECT id, type, state FROM jobs WHERE state IN ('queued', 'running')
                  AND type IN ('action', 'undo', 'purge') AND json_extract(params, '$.action_id') = ?"""
_JOB_WORDS = {"action": "the change itself", "undo": "an Undo", "purge": "emptying its quarantine"}


# The most files one "Restore selected" can name: one page of a change's list.
MAX_RESTORE = 200


def request_undo(conn: sqlite3.Connection, mnt: Path, action_id: int, seqs: list[int] | None = None) -> int:
    """Queue an Undo. A purge of the same quarantine that is only queued (the
    automatic one, due that day) is called off, so it can never delete the
    files first; anything already running or queued for it is waited for
    (issue #73). With ``seqs``, only those files of the change are put back
    ("Restore selected"); the rest stay in quarantine."""
    require_open(conn, mnt)
    a = get_action(conn, action_id)
    if a is None or not a["can_undo"]:
        raise ChangeError("This change cannot be undone.")
    if seqs is not None:
        seqs = sorted(set(seqs))
        if not seqs:
            raise ChangeError("Tick the files to restore first.")
        if len(seqs) > MAX_RESTORE:
            raise ChangeError(f"Restore at most {MAX_RESTORE} files at a time, or undo the whole change.")
        marks = ",".join("?" * len(seqs))
        done = [r[0] for r in conn.execute(
            f"SELECT seq FROM action_items WHERE action_id = ? AND status = 'done' AND seq IN ({marks})",
            [action_id, *seqs])]
        if not done:
            raise ChangeError("None of the ticked files can be restored: they are already back or deleted.")
        seqs = done
    with db.Tx(conn):
        for j in conn.execute(_ACTION_JOBS, (action_id,)).fetchall():
            if j["type"] == "purge" and j["state"] == "queued":
                conn.execute("UPDATE jobs SET state = 'stopped', error = 'Called off by an Undo', finished_at = ? "
                             "WHERE id = ? AND state = 'queued'", (time.time(), j["id"]))
                continue
            raise ChangeError(f"Wait for {_JOB_WORDS[j['type']]} to finish first: it is already "
                              f"{'running' if j['state'] == 'running' else 'waiting to run'}.")
        return _enqueue(conn, action_id, "undo", seqs)


def request_purge(conn: sqlite3.Connection, mnt: Path, action_id: int) -> int:
    require_open(conn, mnt)
    with db.Tx(conn):
        j = conn.execute(_ACTION_JOBS, (action_id,)).fetchone()
        if j is not None:
            raise ChangeError(f"Wait for {_JOB_WORDS[j['type']]} to finish first: it is already "
                              f"{'running' if j['state'] == 'running' else 'waiting to run'}.")
        return _enqueue(conn, action_id, "purge")


def enqueue_due_purges(conn: sqlite3.Connection, days: int) -> int:
    """Queue a purge for quarantines older than ``days`` (0 keeps them)."""
    if days <= 0:
        return 0
    cutoff = time.time() - days * 86400
    due = conn.execute(
        """SELECT a.id FROM actions a WHERE a.purged_at IS NULL AND a.finished_at < ? AND a.state IN ('done', 'stopped')
           AND EXISTS (SELECT 1 FROM action_items i WHERE i.action_id = a.id AND i.status = 'done'
                       AND (i.quarantine != '' OR (a.kind = 'remove' AND i.dst_path != '')))
           AND NOT EXISTS (SELECT 1 FROM action_items i WHERE i.action_id = a.id AND i.status = 'done'
                           AND (substr(i.note, 1, ?) = ? OR substr(i.note, 1, ?) = ?))
           AND NOT EXISTS (SELECT 1 FROM jobs j WHERE j.state IN ('queued', 'running')
                           AND j.type IN ('action', 'undo', 'purge')
                           AND json_extract(j.params, '$.action_id') = a.id)""",
        (cutoff, len(UNDO_FAILED), UNDO_FAILED, len(KEPT_BACK), KEPT_BACK)).fetchall()
    with db.Tx(conn):
        for r in due:
            _enqueue(conn, r["id"], "purge")
    return len(due)


# -- reading actions ---------------------------------------------------------------


def _action_row(conn, r) -> dict:
    a = dict(r)
    a["counts"] = json.loads(a["counts"] or "{}")
    q = conn.execute(
        """SELECT COUNT(*), COALESCE(SUM(size), 0) FROM action_items
           WHERE action_id = ? AND status = 'done' AND (quarantine != '' OR (? = 'remove' AND dst_path != ''))""",
        (a["id"], a["kind"])).fetchone()
    a["quarantined"], a["quarantined_bytes"] = q[0], q[1]
    a["total"] = conn.execute("SELECT COUNT(*) FROM action_items WHERE action_id = ?", (a["id"],)).fetchone()[0]
    a["undo_failed"] = conn.execute("SELECT COUNT(*) FROM action_items WHERE action_id = ? AND status = 'done' "
                                    "AND substr(note, 1, ?) = ?", (a["id"], len(UNDO_FAILED), UNDO_FAILED)).fetchone()[0]
    a["kept_back"] = conn.execute("SELECT COUNT(*) FROM action_items WHERE action_id = ? AND status = 'done' "
                                  "AND substr(note, 1, ?) = ?", (a["id"], len(KEPT_BACK), KEPT_BACK)).fetchone()[0]
    a["done_bytes"] = conn.execute("SELECT COALESCE(SUM(size), 0) FROM action_items WHERE action_id = ? "
                                   "AND status IN ('done', 'purged')", (a["id"],)).fetchone()[0]
    has_done = conn.execute("SELECT 1 FROM action_items WHERE action_id = ? AND status IN ('done', 'running') LIMIT 1",
                            (a["id"],)).fetchone() is not None
    a["can_undo"] = has_done and a["mode"] != "delete" and a["state"] in ("done", "stopped", "failed")
    a["busy"] = conn.execute(
        "SELECT 1 FROM jobs WHERE state IN ('queued', 'running') AND type IN ('action', 'undo', 'purge') "
        "AND json_extract(params, '$.action_id') = ?", (a["id"],)).fetchone() is not None
    return a


def list_actions(conn: sqlite3.Connection, limit: int = 100) -> list[dict]:
    return [_action_row(conn, r) for r in conn.execute("SELECT * FROM actions ORDER BY id DESC LIMIT ?", (limit,))]


def get_action(conn: sqlite3.Connection, action_id: int) -> dict | None:
    r = conn.execute("SELECT * FROM actions WHERE id = ?", (action_id,)).fetchone()
    return _action_row(conn, r) if r else None


def action_items(conn: sqlite3.Connection, action_id: int, status: str = "", page: int = 1,
                 per_page: int = 200) -> tuple[list[dict], int, dict]:
    counts = {r[0]: r[1] for r in conn.execute(
        "SELECT status, COUNT(*) FROM action_items WHERE action_id = ? GROUP BY status", (action_id,))}
    where, args = "action_id = ?", [action_id]
    if status:
        where += " AND status = ?"
        args.append(status)
    total = conn.execute(f"SELECT COUNT(*) FROM action_items WHERE {where}", args).fetchone()[0]
    rows = conn.execute(f"SELECT * FROM action_items WHERE {where} ORDER BY seq LIMIT ? OFFSET ?",
                        args + [per_page, (max(page, 1) - 1) * per_page]).fetchall()
    return [dict(r) for r in rows], total, counts


# -- running -------------------------------------------------------------------------


@dataclass
class RunContext:
    db_path: Path
    mnt: Path
    action_id: int
    control: Control
    status: Status
    job_id: int | None = None
    # An Undo of only these files of the change ("Restore selected"); None: all.
    seqs: tuple[int, ...] | None = None
    # Set when the job moved the saved page totals by what it changed
    # (totals.ChangeTotals); the worker then does not count them all again.
    totals_patched: bool = False


class Skip(Exception):
    """The item is left alone; the message says why."""


def _matches(path: str, size: int, mtime_ns: int) -> os.stat_result:
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        raise Skip("the file is no longer there") from None
    if not stat.S_ISREG(st.st_mode):
        raise Skip("not a regular file any more")
    if st.st_size != size or st.st_mtime_ns != mtime_ns:
        raise Skip("the file changed since the last scan")
    return st


def _inside(path: str, mnt: Path) -> None:
    try:
        safepath.check(path)
    except safepath.UnsafePath:
        raise Skip("unsafe path") from None
    if not safepath.inside(os.path.dirname(path), str(mnt)):
        raise Skip(f"outside {mnt}")


# Every rename, link and delete below goes through deedoop.safepath (rule SC2),
# which refuses to follow a symbolic link anywhere in the path.


def _fs(fn, *args, **kw):
    try:
        return fn(*args, **kw)
    except safepath.Exists:
        raise Skip("something is already at the destination") from None
    except safepath.UnsafePath as e:
        raise Skip(str(e)) from None


def _makedirs(path: str) -> list[str]:
    """Create the missing folders above ``path``; return them, top first."""
    made: list[str] = []
    d = os.path.dirname(path)
    missing = []
    while d and not os.path.isdir(d):
        missing.append(d)
        d = os.path.dirname(d)
    for m in reversed(missing):
        _fs(safepath.mkdir, m, config.folder_mode())
        made.append(m)
    return made


def _rmdirs(dirs: list[str]) -> None:
    for d in reversed(dirs):
        try:
            safepath.rmdir(d)
        except OSError:
            pass  # not empty, or already gone


def _rename_noclobber(src: str, dst: str) -> None:
    _fs(safepath.rename_noclobber, src, dst)


def _unlink(path: str, missing_ok: bool = False) -> None:
    _fs(safepath.unlink, path, missing_ok=missing_ok)


def _hash_file(path: str, size: int, mtime_ns: int, checkpoint, on_bytes=None) -> bytes:
    try:
        return full_hash(path, Expected(size, mtime_ns), checkpoint=checkpoint, on_bytes=on_bytes)
    except FileChanged:
        raise Skip("the file changed while it was being checked") from None


# Methods whose two copies are read again before a step that cannot be undone.
# similar, media_similar: you looked at or listened to both copies in Review.
CHECKED_METHODS = ("exact", "image", "media")
PROGRESS_SECONDS = 1.0


def _checking(status: Status | None, total: int) -> Callable[[int], None] | None:
    """Bytes read while two copies are compared, shown as the job's step
    (a pair of 3 GB videos takes minutes: never silent, see heartbeat.py)."""
    if status is None:
        return None
    seen, last = [0], [0.0]

    def on_bytes(n: int) -> None:
        seen[0] += n
        now = time.monotonic()
        if now - last[0] >= PROGRESS_SECONDS or seen[0] >= total:
            last[0] = now
            status.set(step=f"reading both copies again: {fmt_bytes(seen[0])} of {fmt_bytes(total)}")

    return on_bytes


def _verify_same(item, ctl: Control, src: str | None = None, keep: str | None = None,
                 keep_size: int | None = None, keep_mtime: int | None = None, status: Status | None = None) -> None:
    """Read both copies again: they must still hold the same content.
    ``src`` and ``keep`` default to the item's paths (the quarantine and the
    kept copy's current place when the quarantine is emptied)."""
    method = item["method"]
    src = src or item["src_path"]
    keep = keep or item["keep_path"]
    keep_size = item["keep_size"] if keep_size is None else keep_size
    keep_mtime = item["keep_mtime"] if keep_mtime is None else keep_mtime
    try:
        if method == "exact":
            on_bytes = _checking(status, item["size"] + keep_size)
            a = _hash_file(src, item["size"], item["mtime_ns"], ctl.checkpoint, on_bytes)
            b = _hash_file(keep, keep_size, keep_mtime, ctl.checkpoint, on_bytes)
            if a != b:
                raise Skip("the two copies are no longer identical")
        elif method == "image":
            _verify_image(src, keep, item, keep_size, keep_mtime, ctl)
        elif method == "media":
            _verify_media(src, keep, item, keep_size, keep_mtime, ctl)
    finally:
        if status is not None and method == "exact":
            status.set(step="")
    # similar, media_similar: you looked at or listened to both copies in Review;
    # the checks before it (unchanged, kept copy present) still apply.


def _verify_image(src: str, keep: str, item, keep_size: int, keep_mtime: int, ctl: Control) -> None:
    from .imaging import NotAnImage, read_and_hash_image
    from .scanner import ext_of

    try:
        ha = read_and_hash_image(src, ext_of(src), Expected(item["size"], item["mtime_ns"]), ctl.checkpoint)
        hb = read_and_hash_image(keep, ext_of(keep), Expected(keep_size, keep_mtime), ctl.checkpoint)
    except (FileChanged, NotAnImage):
        raise Skip("could not check the two photos again") from None
    if not ha.get("img_exact") or ha.get("img_exact") != hb.get("img_exact"):
        raise Skip("the two photos no longer have the same image data")


def _verify_media(src: str, keep: str, item, keep_size: int, keep_mtime: int, ctl: Control) -> None:
    # Milestone 7: both files are read again and must still hold the same
    # audio and video streams.
    from .media_index import hash_one

    ka, va = hash_one(src, item["size"], item["mtime_ns"])
    ctl.checkpoint()
    kb, vb = hash_one(keep, keep_size, keep_mtime)
    if ka != "stream" or kb != "stream":
        raise Skip("could not check the two recordings again")
    if va != vb:
        raise Skip("the two files no longer hold the same recording")


def _writable(path: str, mnt: Path) -> None:
    if not writable.current(mnt).writable(path):
        raise Skip(SKIP_OUTSIDE)


def _in_takeout_set(conn, file_id: int) -> bool:
    r = conn.execute("SELECT takeout_set FROM archives WHERE file_id = ?", (file_id,)).fetchone()
    return bool(r and r["takeout_set"])


# (action id, takeout set) -> why a part of that set cannot go, or None: checked
# once per set and run, the first time one of its parts comes up. Cleared when a
# run starts (jobs run one at a time), so it never outlives the run.
_SET_CHECKS: dict[tuple[int, str], str | None] = {}


def _set_uncovered(conn, item: sqlite3.Row, level: str, threshold: int | None, ctl: Control,
                   exclude) -> str | None:
    """A Takeout goes with all its parts or not at all. At "exact or similar"
    a part is expected to fail (a similar photo nobody chose in Review, issue
    #66), and the page no longer checks that ahead (covered_archives live=False),
    so before the first part goes every other waiting part of its set is checked.
    Each part is still checked again just before it is removed."""
    from .archive_index import uncovered_member

    if level != "similar":
        return None
    r = conn.execute("SELECT takeout_set FROM archives WHERE file_id = ?", (item["file_id"],)).fetchone()
    if r is None or not r["takeout_set"]:
        return None
    key = (item["action_id"], r["takeout_set"])
    if key not in _SET_CHECKS:
        reason = None
        for o in conn.execute(
                """SELECT ai.file_id, ai.src_user FROM action_items ai CROSS JOIN archives a ON a.file_id = ai.file_id
                   WHERE ai.action_id = ? AND a.takeout_set = ? AND ai.file_id != ? AND ai.status = 'pending'
                   ORDER BY ai.seq""", (item["action_id"], r["takeout_set"], item["file_id"])):
            if why := uncovered_member(conn, o["file_id"], level, threshold, ctl.checkpoint, json_only_ok=True,
                                       exclude=exclude):
                reason = f"another part of this Takeout, {o['src_user']}, stays: {why}"
                break
        _SET_CHECKS[key] = reason
    return _SET_CHECKS[key]


def _count_repeated_names(conn, file_id: int, path: str) -> None:
    """A zip indexed before repeated paths were counted (issue #65): count them
    now from its central directory, so the check below sees them."""
    r = conn.execute("SELECT kind, unstored FROM archives WHERE file_id = ?", (file_id,)).fetchone()
    if r is None or r["kind"] != "zip" or r["unstored"] is not None:
        return
    from .archives import zip_repeated_names

    try:
        n = zip_repeated_names(path)
    except (OSError, ValueError, zipfile.BadZipFile) as e:
        raise Skip(f"could not list the files inside again: {e}") from None
    conn.execute("UPDATE archives SET unstored = ? WHERE file_id = ?", (n, file_id))


def _remove_archive(conn, item: sqlite3.Row, mode: str, mnt: Path, ctl: Control, w: Waiting | None = None) -> dict:
    """A whole archive: unchanged since the scan, and every file inside still
    has an unchanged copy on disk at the level you confirmed."""
    from .archive_index import uncovered_member

    src = item["src_path"]
    _inside(src, mnt)
    _writable(src, mnt)
    _matches(src, item["size"], item["mtime_ns"])
    _count_repeated_names(conn, item["file_id"], src)
    level = ARCHIVE_METHODS[item["method"]]
    threshold = _threshold(db.get_settings(conn))
    if level == "similar" and threshold is None:
        raise Skip("similar photo matching was turned off")
    # A loose copy another waiting change will remove does not count (issue #64).
    if reason := uncovered_member(conn, item["file_id"], level, threshold, ctl.checkpoint,
                                  json_only_ok=_in_takeout_set(conn, item["file_id"]),
                                  exclude=w.removing if w else frozenset()):
        raise Skip(reason)
    if reason := _set_uncovered(conn, item, level, threshold, ctl, w.removing if w else frozenset()):
        raise Skip(reason)
    ctl.checkpoint()
    if mode == "delete":
        _unlink(src)
        return {"note": "deleted"}
    if mode != "quarantine":
        raise Skip("archives go to the quarantine or are deleted")
    q = item["dst_path"]
    _inside(q, mnt)
    if not writable.current(mnt).same_folder(src, q):
        raise Skip("the quarantine is not in the same writable folder")
    made = _makedirs(q)
    _rename_noclobber(src, q)
    return {"note": "", "made_dirs": made}


def _remove(item: sqlite3.Row, mode: str, mnt: Path, ctl: Control, w: Waiting | None = None,
            status: Status | None = None, paranoid: bool = False) -> dict:
    src, keep = item["src_path"], item["keep_path"]
    if w is not None:  # issue #64: checked again, a change may have been queued since this one
        if item["file_id"] in w.kept:
            raise Skip(SKIP_KEPT_ELSEWHERE)
        if item["keep_id"] is not None and item["keep_id"] in w.removing:
            raise Skip(SKIP_KEEP_GOING)
    _inside(src, mnt)
    _writable(src, mnt)
    st = _matches(src, item["size"], item["mtime_ns"])
    if item["keep_id"] is None:
        # "Mark all for removal" / "Remove both": you chose to keep no copy, so
        # there is nothing to compare with and nothing to link to.
        if mode == "hardlink":
            raise Skip("no copy is kept, so there is nothing to link to")
        ctl.checkpoint()
        if mode == "delete":
            _unlink(src)
            return {"note": "deleted; no copy kept"}
        q = item["dst_path"]
        _inside(q, mnt)
        made = _makedirs(q)
        _rename_noclobber(src, q)
        return {"note": "no copy kept", "made_dirs": made}
    try:
        ks = _matches(keep, item["keep_size"], item["keep_mtime"])
    except Skip as e:
        raise Skip(f"the copy to keep: {e}") from None
    if (st.st_dev, st.st_ino) == (ks.st_dev, ks.st_ino):
        raise Skip("it is the same file as the copy to keep (a hardlink)")
    if mode == "hardlink":
        if item["method"] != "exact":
            raise Skip("only exact copies can become hardlinks")
        if st.st_dev != ks.st_dev:
            raise Skip("on another disk: a hardlink needs both copies on the same disk")
        if not writable.current(mnt).same_folder(src, keep):
            raise Skip(SKIP_HARDLINK)
    if mode != "quarantine" and paranoid:
        # Paranoid mode: a delete cannot be undone and a hardlink swaps the
        # content, so read both copies now. A quarantine move is a rename that
        # Undo reverses; its read waits until the quarantine is emptied (run_purge).
        _verify_same(item, ctl, status=status)
    ctl.checkpoint()
    if mode == "delete":
        _unlink(src)
        return {"note": "deleted"}
    q = item["dst_path"]
    _inside(q, mnt)
    if not writable.current(mnt).same_folder(src, q):
        raise Skip("the quarantine is not in the same writable folder")
    made = _makedirs(q)
    _rename_noclobber(src, q)
    if mode == "hardlink":
        try:
            _fs(safepath.link, keep, src)
        except (OSError, Skip) as e:
            _rename_noclobber(q, src)  # put it back
            _rmdirs(made)
            raise Skip(f"could not make the hardlink: {getattr(e, 'strerror', None) or e}") from None
        return {"note": "now a hardlink to the kept copy; original in quarantine", "made_dirs": made}
    return {"note": "", "made_dirs": made}


def _copy_verified(src: str, dst: str, size: int, mtime_ns: int, ctl: Control) -> None:
    tmp = dst + ".deedoop-partial"
    if os.path.lexists(tmp):
        raise Skip("a leftover partial copy is in the way")
    want = _hash_file(src, size, mtime_ns, ctl.checkpoint)
    try:
        with open(src, "rb") as fi, _fs(safepath.open_new, tmp) as fo:
            h = blake3.blake3()
            while True:
                ctl.checkpoint()
                b = fi.read(4 << 20)
                if not b:
                    break
                fo.write(b)
            fo.flush()
            os.fsync(fo.fileno())
        shutil.copystat(src, tmp)
        with open(tmp, "rb") as f:
            while b := f.read(4 << 20):
                h.update(b)
        if h.digest() != want:
            raise Skip("the copy did not match the original")
        _rename_noclobber(tmp, dst)
    finally:
        if os.path.lexists(tmp):
            _unlink(tmp, missing_ok=True)


def _move(item: sqlite3.Row, mnt: Path, ctl: Control) -> dict:
    src, dst = item["src_path"], item["dst_path"]
    _inside(src, mnt)
    _inside(dst, mnt)
    _writable(src, mnt)
    _writable(dst, mnt)
    _matches(src, item["size"], item["mtime_ns"])
    if os.path.lexists(dst) or (item["dst_user"] and os.path.lexists(item["dst_user"])):
        raise Skip("something is already at the destination")
    made = _makedirs(dst)
    try:
        if item["note"] == "copy":
            _copy_verified(src, dst, item["size"], item["mtime_ns"], ctl)
            copy = os.lstat(dst)
            q = item["quarantine"]
            made_q: list[str] = []
            try:
                made_q = _makedirs(q)
                _rename_noclobber(src, q)
            except BaseException:
                # The original stays where it was, so the checked copy goes:
                # left there, it would be a duplicate the index knows nothing
                # about (issue #74).
                _rmdirs(made_q)
                try:
                    now = os.lstat(dst)
                except OSError:
                    now = None
                if now is not None and (now.st_dev, now.st_ino) == (copy.st_dev, copy.st_ino):
                    _unlink(dst)
                raise
            return {"note": "copied and checked; original in quarantine", "made_dirs": made + made_q}
        try:
            _rename_noclobber(src, dst)
        except OSError as e:
            raise Skip(f"could not move: {e.strerror}") from None
    except BaseException:
        _rmdirs(made)
        raise
    return {"note": "", "made_dirs": made}


def _locate(conn, path: str) -> tuple[int, str, str] | None:
    """The index root, folder and name of a physical path."""
    best = None
    for r in conn.execute("SELECT id, path FROM roots WHERE enabled = 1"):
        p = r["path"].rstrip("/") + "/"
        if path.startswith(p) and (best is None or len(p) > len(best[1])):
            best = (r["id"], p)
    if best is None:
        return None
    rel = path[len(best[1]):]
    d, _, n = rel.rpartition("/")
    return best[0], d, n


def _index_moved(conn, file_id: int, path: str) -> None:
    loc = _locate(conn, path)
    if loc is None:
        conn.execute("UPDATE files SET state = 'gone' WHERE id = ?", (file_id,))
        return
    conn.execute("DELETE FROM files WHERE root_id = ? AND dir = ? AND name = ? AND container_id = 0 AND id != ?",
                 (*loc, file_id))
    conn.execute("UPDATE files SET root_id = ?, dir = ?, name = ?, state = 'present' WHERE id = ?", (*loc, file_id))


def _index_stat(conn, file_id: int, path: str) -> None:
    """Record a file's new inode, date and size after a change that kept its
    bytes (a hardlink to an exact copy, a checked copy, an Undo). Listed in
    same_content, it keeps its photo details, fingerprint and archive contents
    rather than having the triggers drop them for the next scan (issue #71).
    Called inside the item's transaction."""
    try:
        st = os.lstat(path)
    except OSError:
        return
    conn.execute("INSERT OR IGNORE INTO same_content(file_id) VALUES (?)", (file_id,))
    conn.execute("UPDATE files SET dev = ?, inode = ?, nlink = ?, mtime_ns = ?, size = ? WHERE id = ?",
                 (st.st_dev, st.st_ino, st.st_nlink, st.st_mtime_ns, st.st_size, file_id))
    conn.execute("DELETE FROM same_content WHERE file_id = ?", (file_id,))


def _threshold(settings: dict) -> int | None:
    """The similar photo threshold while similar matching is on, else None."""
    from . import scanners
    from .similar import DEFAULT_THRESHOLD, MAX_DISTANCE

    if not (settings["similar_matching"] and scanners.active(settings, "photo")):
        return None
    try:
        return max(0, min(int(settings["similar_threshold"]), MAX_DISTANCE))
    except (TypeError, ValueError):
        return DEFAULT_THRESHOLD


def _refresh_groups(conn, file_ids: set[int], say: Callable[..., None] | None = None,
                    track=None, cover=None) -> None:
    """Bring the groups and the archive coverage up to date with the files a
    change touched (removed, moved, linked or put back).

    Only what those files take part in is worked out again: the exact and
    same-photo groups of their hashes, the archives holding the same content,
    and the similar and re-encoded groups when one of the files is in them.
    A full regroup and coverage pass (minutes on a big index, part of it
    holding the write lock) used to run after every change, even of one file,
    and after every Undo (issue #76).

    ``say(step=, done=, todo=, unit=)`` hears each step, for the job's status
    and log: this part once ran for hours with nothing to show for it.
    ``track`` (totals.ChangeTotals) reads the groups about to be rebuilt;
    ``cover`` (archive_index.CoverageChange) moves the archives' coverage by
    what changed instead of working out every member again."""
    from . import scanners
    from .archive_index import archives_sharing, refresh_coverage
    from .engine import rebuild_exact_groups, rebuild_image_groups

    if not file_ids:
        return
    say = say or (lambda **kw: None)
    s = db.get_settings(conn)
    ids = set(file_ids)
    say(step=f"looking up {len(ids):,} changed files")
    # an archive's members (and those of archives inside it) went with it
    ids |= _ids(conn, "SELECT id FROM files WHERE container_id != 0 AND container_id IN ({0})", ids)
    ids |= _ids(conn, "SELECT id FROM files WHERE container_id != 0 AND container_id IN ({0})", ids)
    blake = set(_values(conn, ids, "blake3"))
    members = scanners.active(s, "archive")
    min_size = max(1, int(s["min_size"]))
    photo = scanners.active(s, "photo")
    imgs = set(_values(conn, ids, "img_exact")) if photo and s["image_matching"] else set()
    # songs and videos: the groups of their stream hashes, and the re-encoded
    # groups of the pairs they are in (a put-back file rejoins its groups too)
    kinds = bool(scanners.media_kinds(s))
    media = set(_values(conn, ids, "stream")) if kinds else set()  # the media groups' keys
    in_media = set(_ids(conn, "SELECT a FROM media_pairs WHERE a IN ({0}) UNION "
                              "SELECT b FROM media_pairs WHERE b IN ({0})", ids)) if kinds else set()
    if track is not None:
        say(step="reading the groups before")
        track.groups_before(conn, blake, imgs, media)
    if blake:
        say(step="exact copies")
        rebuild_exact_groups(conn, min_size, members=members, only=blake)
    if imgs:
        say(step="same photo, other metadata")
        rebuild_image_groups(conn, min_size, members=members, only=imgs)
    if photo and s["similar_matching"] and (paired := _ids(
            conn, "SELECT a FROM similar_pairs WHERE a IN ({0}) UNION SELECT b FROM similar_pairs WHERE b IN ({0})", ids)):
        from .similar import rebuild_similar_for_files

        say(step="similar photos")
        rebuild_similar_for_files(conn, _threshold(s) or 0, set(paired))  # only the groups around them
    if media or in_media:
        from . import media_similar
        from .media_index import rebuild_media_groups

        say(step="songs and videos")
        if media:
            rebuild_media_groups(conn, scanners.media_exts(s), min_size, only=media)
        if in_media:
            media_similar.rebuild_for_files(conn, in_media)
    # A removed copy can be the one an archive counted on: its coverage is
    # worked out again, so the Archives tab never shows a stale 100%.
    say(step="archives sharing content")
    own = ids & {r[0] for r in conn.execute("SELECT file_id FROM archives")}
    if cover is not None:
        say(step="archive coverage")
        cover.finish(conn, skip=own)
        archives = own  # an archive removed or put back is worked out whole
    else:
        archives = archives_sharing(conn, ids, progress=say) | own
    if archives:
        say(step="archive coverage")
        refresh_coverage(conn, _threshold(s), only=archives, progress=say)
    say(step="")


def _track(conn, ctx: RunContext, file_ids: set[int]):
    """Read what the page totals count of the files this job will touch
    (totals.ChangeTotals). None when that fails: the worker then counts all."""
    from . import totals

    try:
        return totals.ChangeTotals(conn, file_ids)
    except sqlite3.Error:
        log.exception("change %s: could not read the files for the page totals", ctx.action_id)
        return None


def _cover(conn, ctx: RunContext, file_ids: set[int]):
    """Read the coverage of the archive members that share content with the
    files this job will touch (archive_index.CoverageChange). None when that
    fails: every archive sharing content is then worked out again."""
    from . import totals
    from .archive_index import CoverageChange

    try:
        ctx.status.set(step="reading archive coverage")
        return CoverageChange(conn, totals._with_members(conn, set(file_ids)), _threshold(db.get_settings(conn)))
    except sqlite3.Error:
        log.exception("change %s: could not read the archives' coverage", ctx.action_id)
        return None
    finally:
        ctx.status.set(step="")


def _finish_totals(conn, ctx: RunContext, track, job_type: str) -> None:
    """Move the saved page totals by what the job changed, in place of a
    recount of the whole index (minutes on an array disk)."""
    if track is None:
        return
    ctx.status.set(phase="totals", step="by what changed")
    try:
        ctx.totals_patched = track.finish(conn, job_type, ctx.job_id)
    except sqlite3.Error:
        log.exception("change %s: could not update the page totals in place", ctx.action_id)
    ctx.status.set(step="")


def _ids(conn, sql: str, ids: set[int], extra: tuple = ()) -> set[int]:
    """Run ``sql`` over ``ids`` in chunks: each ``{0}`` becomes a list of
    placeholders for the chunk (SC5), after the ``extra`` parameters."""
    out: set = set()
    lst = list(ids)
    for i in range(0, len(lst), 400):
        chunk = lst[i:i + 400]
        q = sql.format(",".join("?" * len(chunk)))
        out.update(r[0] for r in conn.execute(q, [*extra, *(chunk * sql.count("{0}"))]))
    return out


def _values(conn, ids: set[int], kind: str) -> set[bytes]:
    return _ids(conn, "SELECT value FROM hashes WHERE kind = ? AND file_id IN ({0})", ids, (kind,))


def _touched(conn, action_id: int, status: str) -> set[int]:
    return {r[0] for r in conn.execute("SELECT file_id FROM action_items WHERE action_id = ? AND status = ?",
                                       (action_id, status))}


def _finish(conn, action_id: int, state: str | None = None) -> dict:
    counts = {r[0]: r[1] for r in conn.execute(
        "SELECT status, COUNT(*) FROM action_items WHERE action_id = ? GROUP BY status", (action_id,))}
    sets, args = ["counts = ?"], [json.dumps(counts)]
    if state:
        sets.append("state = ?")
        args.append(state)
    conn.execute(f"UPDATE actions SET {', '.join(sets)} WHERE id = ?", args + [action_id])
    return counts


def close_action(conn: sqlite3.Connection, action_id: int | None) -> None:
    """A change job ended without recording its end (its process was killed,
    out of memory say, or its last step failed): mark the change failed, so it
    gets its Undo button and its quarantine is emptied on time. Items it left
    half-way stay 'running' until Undo, Resume or emptying looks at them (issue #68)."""
    if action_id is None:
        return
    with db.Tx(conn):
        cur = conn.execute("UPDATE actions SET state = 'failed', finished_at = COALESCE(finished_at, ?) "
                           "WHERE id = ? AND state IN ('queued', 'running')", (time.time(), action_id))
        if cur.rowcount:
            _finish(conn, action_id)


def _journal_connection(path: Path) -> sqlite3.Connection:
    """A change job's connection: each commit reaches the disk before the next
    file is touched, so a power cut cannot take back a journal entry for a file
    already moved (WAL with synchronous=NORMAL may lose the last commits; issue #69)."""
    conn = db.connect(path)
    conn.execute("PRAGMA synchronous=FULL")
    return conn


def _record_done(conn, a, it, note: str, made_dirs: list[str]) -> None:
    """The item is done on disk: say so in the journal and the index, together."""
    with db.Tx(conn):
        conn.execute("UPDATE action_items SET status = 'done', note = ?, made_dirs = ?, done_at = ? "
                     "WHERE action_id = ? AND seq = ?",
                     (note, json.dumps(made_dirs), time.time(), a["id"], it["seq"]))
        if a["kind"] == "move":
            _index_moved(conn, it["file_id"], it["dst_path"])
            if it["note"] == "copy":
                _index_stat(conn, it["file_id"], it["dst_path"])
        elif a["mode"] == "hardlink":
            _index_stat(conn, it["file_id"], it["src_path"])
        else:
            conn.execute("UPDATE files SET state = 'gone' WHERE id = ?", (it["file_id"],))
            if it["method"] in ARCHIVE_METHODS:
                _set_members_state(conn, it["file_id"], "gone")


def _ino(path: str) -> tuple[int, int] | None:
    try:
        st = os.lstat(path)
    except OSError:
        return None
    return (st.st_dev, st.st_ino)


def _set_status(conn, a, it, status: str, note: str) -> None:
    conn.execute("UPDATE action_items SET status = ?, note = ? WHERE action_id = ? AND seq = ?",
                 (status, note, a["id"], it["seq"]))


def reconcile(conn: sqlite3.Connection, a, mnt: Path) -> int:
    """Finish the items a run left 'running': the disk may or may not have
    changed before it stopped (a crash, a forced stop, a power cut). Each one
    is looked at on disk and either recorded as done, put back as it was, or
    left to run again. Returns how many were looked at (issue #69)."""
    items = conn.execute("SELECT * FROM action_items WHERE action_id = ? AND status = 'running'",
                         (a["id"],)).fetchall()
    for it in items:
        try:
            _reconcile_item(conn, a, it, mnt)
        except (Skip, OSError) as e:
            _set_status(conn, a, it, "failed", f"interrupted, and could not be checked again: {e}")
    return len(items)


def _reconcile_item(conn, a, it, mnt: Path) -> None:
    src = it["src_path"]
    _inside(src, mnt)
    later = "interrupted; finished when checked again"
    if a["kind"] == "move":
        dst = it["dst_path"]
        _inside(dst, mnt)
        if it["note"] == "copy":
            q = it["quarantine"]
            tmp = dst + ".deedoop-partial"
            if os.path.lexists(tmp):
                _unlink(tmp, missing_ok=True)  # deedoop's own half-written copy
            if _ino(dst) is None:
                _set_status(conn, a, it, "pending", "")
            elif _ino(src) is not None and _ino(q) is None:
                # the copy was checked before it got its name: only the original's move was left
                _makedirs(q)
                _rename_noclobber(src, q)
                _record_done(conn, a, it, "copied and checked; original in quarantine (" + later + ")", [])
            elif _ino(src) is None:
                _record_done(conn, a, it, "copied and checked; original in quarantine (" + later + ")", [])
            else:
                _set_status(conn, a, it, "failed", "interrupted: the original, its copy and the quarantine all hold "
                                                   "a file; nothing was changed")
            return
        s_ino, d_ino = _ino(src), _ino(dst)
        if d_ino is None:
            _set_status(conn, a, it, "pending", "")
        elif s_ino is None:
            _record_done(conn, a, it, later, [])
        elif s_ino == d_ino:  # linked to its new name, the old one not yet removed
            _unlink(src)
            _record_done(conn, a, it, later, [])
        else:
            _set_status(conn, a, it, "pending", "")  # runs again; the taken destination makes it skip
        return
    if a["mode"] == "delete":
        if _ino(src) is None:
            _record_done(conn, a, it, "deleted (" + later + ")", [])
        else:
            _set_status(conn, a, it, "pending", "")
        return
    q = it["dst_path"]
    _inside(q, mnt)
    s_ino, q_ino = _ino(src), _ino(q)
    if a["mode"] == "hardlink":
        k_ino = _ino(it["keep_path"]) if it["keep_path"] else None
        if q_ino is None:
            _set_status(conn, a, it, "pending", "")
        elif s_ino is None:
            # moved to the quarantine, the link never made: put the original back
            _rename_noclobber(q, src)
            _set_status(conn, a, it, "skipped", "interrupted before the hardlink was made; put back as it was")
        elif s_ino == k_ino:
            _record_done(conn, a, it, "now a hardlink to the kept copy; original in quarantine (" + later + ")", [])
        elif s_ino == q_ino:  # half-way through the move to the quarantine: undo it
            _unlink(q)
            _set_status(conn, a, it, "pending", "")
        else:
            _set_status(conn, a, it, "failed", "interrupted: another file is at its place; the original is in "
                                               "the quarantine")
        return
    if q_ino is None:
        _set_status(conn, a, it, "pending", "")
    elif s_ino is None:
        _record_done(conn, a, it, later, [])
    elif s_ino == q_ino:  # linked into the quarantine, its old name not yet removed
        _unlink(src)
        _record_done(conn, a, it, later, [])
    else:
        _set_status(conn, a, it, "pending", "")


WAITING_REFRESH = 30.0  # seconds: changes queued from the web UI while this one runs are seen this soon


def run_action(ctx: RunContext) -> dict:
    conn = _journal_connection(ctx.db_path)
    try:
        a = conn.execute("SELECT * FROM actions WHERE id = ?", (ctx.action_id,)).fetchone()
        if a is None:
            raise ChangeError("No such action")
        require_open(conn, ctx.mnt)
        conn.execute("UPDATE actions SET state = 'running' WHERE id = ?", (a["id"],))
        reconcile(conn, a, ctx.mnt)  # items an earlier run left half-way (issue #69)
        items = conn.execute("SELECT * FROM action_items WHERE action_id = ? AND status = 'pending' ORDER BY seq",
                             (a["id"],)).fetchall()
        total = conn.execute("SELECT COUNT(*) FROM action_items WHERE action_id = ?", (a["id"],)).fetchone()[0]
        done = total - len(items)
        ctx.status.set(phase="changes", action=a["id"], todo=total, done=done, current="")
        track = _track(conn, ctx, {it["file_id"] for it in items})
        cover = _cover(conn, ctx, {it["file_id"] for it in items})
        state = "done"
        w, w_at = waiting(conn, other_than=a["id"]), time.monotonic()
        _SET_CHECKS.clear()  # a resumed run checks its Takeouts again
        paranoid = bool(db.get_settings(conn)["paranoid_checks"])
        try:
            for it in items:
                ctx.control.checkpoint()
                if time.monotonic() - w_at > WAITING_REFRESH:
                    w, w_at = waiting(conn, other_than=a["id"]), time.monotonic()
                ctx.status.set(current=it["src_user"], done=done)
                # Journal first, then the disk (issue #69): a crash or power cut
                # between the two leaves the item 'running', and the next run, Undo
                # or emptying of the quarantine looks at both paths to finish it.
                conn.execute("UPDATE action_items SET status = 'running' WHERE action_id = ? AND seq = ?",
                             (a["id"], it["seq"]))
                try:
                    if a["kind"] == "move":
                        res = _move(it, ctx.mnt, ctx.control)
                    elif it["method"] in ARCHIVE_METHODS:
                        res = _remove_archive(conn, it, a["mode"], ctx.mnt, ctx.control, w)
                    else:
                        res = _remove(it, a["mode"], ctx.mnt, ctx.control, w, ctx.status, paranoid)
                    _record_done(conn, a, it, res.get("note", ""), res.get("made_dirs", []))
                except Stopped:
                    # stopped before anything on disk changed (every checkpoint comes first)
                    conn.execute("UPDATE action_items SET status = 'pending' WHERE action_id = ? AND seq = ?",
                                 (a["id"], it["seq"]))
                    raise
                except Skip as e:
                    conn.execute("UPDATE action_items SET status = 'skipped', note = ? WHERE action_id = ? AND seq = ?",
                                 (str(e), a["id"], it["seq"]))
                except OSError as e:
                    log.warning("change failed for %s: %s", it["src_path"], e)
                    conn.execute("UPDATE action_items SET status = 'failed', note = ? WHERE action_id = ? AND seq = ?",
                                 (f"{e.strerror or e}", a["id"], it["seq"]))
                done += 1
                ctx.status.set(done=done)
        except Stopped:
            state = "stopped"
            raise
        except Exception:
            state = "failed"
            raise
        finally:
            ctx.status.set(phase="group", current="")
            _refresh_groups(conn, _touched(conn, a["id"], "done"), say=ctx.status.set, track=track, cover=cover)
            _finish_totals(conn, ctx, track, "action")
            conn.execute("UPDATE actions SET finished_at = ? WHERE id = ?", (time.time(), a["id"]))
            counts = _finish(conn, a["id"], state)
            if a["plan_id"]:
                from . import plans

                plans.recheck(conn, a["plan_id"])
        return {"action": a["id"], **counts}
    finally:
        conn.close()


def run_undo(ctx: RunContext) -> dict:
    conn = _journal_connection(ctx.db_path)
    try:
        a = conn.execute("SELECT * FROM actions WHERE id = ?", (ctx.action_id,)).fetchone()
        require_open(conn, ctx.mnt)
        reconcile(conn, a, ctx.mnt)  # an interrupted run's items first (issue #69)
        if a["mode"] == "delete":
            raise ChangeError("Deleted files cannot be restored")
        items = conn.execute("SELECT * FROM action_items WHERE action_id = ? AND status = 'done' ORDER BY seq DESC",
                             (a["id"],)).fetchall()
        if ctx.seqs is not None:
            wanted = set(ctx.seqs)
            items = [it for it in items if it["seq"] in wanted]
        ctx.status.set(phase="undo", action=a["id"], todo=len(items), done=0)
        track = _track(conn, ctx, {it["file_id"] for it in items})
        cover = _cover(conn, ctx, {it["file_id"] for it in items})
        undone = failed = 0
        restored: set[int] = set()  # regroup only what this run put back, not earlier restores
        try:
            for n, it in enumerate(items, 1):
                ctx.control.checkpoint()
                ctx.status.set(current=it["src_user"], done=n - 1)
                try:
                    _undo_item(a, it, ctx.mnt)
                except (Skip, OSError) as e:
                    failed += 1
                    conn.execute("UPDATE action_items SET note = ? WHERE action_id = ? AND seq = ?",
                                 (f"{UNDO_FAILED}{e}", a["id"], it["seq"]))
                    continue
                undone += 1
                restored.add(it["file_id"])
                with db.Tx(conn):
                    conn.execute("UPDATE action_items SET status = 'undone', note = 'restored' WHERE action_id = ? "
                                 "AND seq = ?", (a["id"], it["seq"]))
                    if a["kind"] == "move":
                        _index_moved(conn, it["file_id"], it["src_path"])
                        if it["note"].startswith("copied"):
                            _index_stat(conn, it["file_id"], it["src_path"])
                    else:
                        conn.execute("UPDATE files SET state = 'present' WHERE id = ?", (it["file_id"],))
                        if it["method"] in ARCHIVE_METHODS:
                            _set_members_state(conn, it["file_id"], "present")
                        if a["mode"] == "hardlink":
                            _index_stat(conn, it["file_id"], it["src_path"])
        finally:
            ctx.status.set(phase="group", current="")
            _refresh_groups(conn, restored, say=ctx.status.set, track=track, cover=cover)
            _finish_totals(conn, ctx, track, "undo")
            left = conn.execute("SELECT COUNT(*) FROM action_items WHERE action_id = ? AND status = 'done'",
                                (a["id"],)).fetchone()[0]
            if left == 0:
                conn.execute("UPDATE actions SET undone_at = ? WHERE id = ?", (time.time(), a["id"]))
            _finish(conn, a["id"], "undone" if left == 0 else None)
            if a["plan_id"]:
                from . import plans

                plans.recheck(conn, a["plan_id"])
        return {"undone": undone, "failed": failed}
    finally:
        conn.close()


def _undo_item(a, it, mnt: Path) -> None:
    src = it["src_path"]
    _inside(src, mnt)
    _writable(src, mnt)
    if a["kind"] == "move":
        dst = it["dst_path"]
        _matches(dst, it["size"], it["mtime_ns"])
        if it["note"].startswith("copied"):
            q = it["quarantine"]
            if not os.path.lexists(q):
                raise Skip("the original is no longer in quarantine")
            _makedirs(src)
            _rename_noclobber(q, src)
            _unlink(dst)
        else:
            _makedirs(src)
            _rename_noclobber(dst, src)
        _rmdirs(json.loads(it["made_dirs"] or "[]"))
        return
    q = it["dst_path"]
    if not os.path.lexists(q):
        raise Skip("the file is no longer in quarantine")
    if a["mode"] == "hardlink":
        try:
            ls, ks = os.lstat(src), os.lstat(it["keep_path"])
        except FileNotFoundError:
            ls = ks = None
        if ls is not None:
            if (ls.st_dev, ls.st_ino) != (ks.st_dev, ks.st_ino):
                raise Skip("the hardlink was replaced by another file")
            _unlink(src)
    _makedirs(src)
    _rename_noclobber(q, src)
    _rmdirs(json.loads(it["made_dirs"] or "[]"))


def run_purge(ctx: RunContext) -> dict:
    """Delete an action's quarantined files for good."""
    conn = _journal_connection(ctx.db_path)
    try:
        a = conn.execute("SELECT * FROM actions WHERE id = ?", (ctx.action_id,)).fetchone()
        require_open(conn, ctx.mnt)
        reconcile(conn, a, ctx.mnt)  # an interrupted run's items first (issue #69)
        items = conn.execute("SELECT * FROM action_items WHERE action_id = ? AND status = 'done' ORDER BY seq",
                             (a["id"],)).fetchall()
        purged = kept = 0
        roots = set()
        ctx.status.set(phase="purge", action=a["id"], todo=len(items), done=0, current="")
        paranoid = bool(db.get_settings(conn)["paranoid_checks"])
        for n, it in enumerate(items):
            ctx.control.checkpoint()
            ctx.status.set(done=n)
            q = it["quarantine"] or (it["dst_path"] if a["kind"] == "remove" else "")
            if not q or f"/{QUARANTINE_DIR}/{a['id']}/" not in q:
                continue
            _inside(q, ctx.mnt)
            if not writable.current(ctx.mnt).writable(q):
                continue  # its folder is no longer writable: left for a later purge
            ctx.status.set(current=it["src_user"] or it["src_path"])
            if why := _still_kept_elsewhere(conn, a, it, q, ctx, paranoid):
                kept += 1
                conn.execute("UPDATE action_items SET note = ? WHERE action_id = ? AND seq = ?",
                             (KEPT_BACK + why, a["id"], it["seq"]))
                continue
            try:
                _unlink(q, missing_ok=True)
            except Skip:
                continue
            purged += 1
            roots.add(q.split(f"/{QUARANTINE_DIR}/")[0] + f"/{QUARANTINE_DIR}")
            conn.execute("UPDATE action_items SET status = 'purged' WHERE action_id = ? AND seq = ?",
                         (a["id"], it["seq"]))
        for r in roots:  # remove the emptied folders, never anything with files left in it
            top = f"{r}/{a['id']}"
            for d, _subdirs, _files in sorted(os.walk(top, topdown=False), key=lambda x: -len(x[0])):
                try:
                    safepath.rmdir(d)
                except OSError:
                    pass
            try:
                safepath.rmdir(r)
            except OSError:
                pass
        ctx.status.set(done=len(items), current="")
        if not kept:  # a file kept back keeps the change's quarantine (and its Undo) open
            conn.execute("UPDATE actions SET purged_at = ? WHERE id = ?", (time.time(), a["id"]))
        _finish(conn, a["id"])
        return {"purged": purged, "kept": kept} if kept else {"purged": purged}
    finally:
        conn.close()


def _still_kept_elsewhere(conn, a, it, q: str, ctx: RunContext, paranoid: bool = False) -> str:
    """Before a quarantined copy is deleted for good: "" when the copy you
    kept is still there and unchanged (size and date: the scan's hash is
    trusted), else why not (rule SC2: never lose the last copy). In paranoid
    mode both files are read again too."""
    if a["kind"] != "remove" or a["mode"] != "quarantine" or it["keep_id"] is None:
        return ""  # a plan's move, an archive, a hardlink (checked when linked) or no copy kept by your choice
    if it["method"] not in CHECKED_METHODS:
        return ""  # similar photos and recordings: you compared them yourself in Review
    try:
        _matches(q, it["size"], it["mtime_ns"])
    except Skip as e:
        return f"the file in the quarantine: {e}"
    # The kept copy where it was, or where the index says it is now (Organize
    # may have moved it), with the size and date it had when it was hashed.
    places = [it["keep_path"]]
    r = conn.execute("SELECT r.path, f.dir, f.name FROM files f JOIN roots r ON r.id = f.root_id "
                     "WHERE f.id = ? AND f.state = 'present' AND f.container_id = 0", (it["keep_id"],)).fetchone()
    if r is not None and (now := _join(r["path"], r["dir"], r["name"])) != places[0]:
        places.append(now)
    size, mtime = it["keep_size"], it["keep_mtime"]
    why = ""
    for path in places:
        try:
            ks = _matches(path, size, mtime)
        except Skip as e:
            why = f"the copy you kept: {e}"
            continue
        qs = os.lstat(q)
        if (qs.st_dev, qs.st_ino) == (ks.st_dev, ks.st_ino):
            return "it is the same file as the copy you kept"
        if not paranoid:
            return ""
        try:
            _verify_same(it, ctx.control, src=q, keep=path, keep_size=size, keep_mtime=mtime, status=ctx.status)
            return ""
        except Skip as e:
            why = str(e)
        except OSError as e:
            why = f"could not read the two copies again: {e.strerror or e}"
    return why
