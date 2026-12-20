"""Marks, gate checks, previews, and waiting-change checks for deedoop.changes."""

from __future__ import annotations

import logging
import os
import sqlite3
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from .. import db, writable
from ..scanner import QUARANTINE_DIR

log = logging.getLogger(__package__)


def _pkg():
    return sys.modules[__package__]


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


class Skip(Exception):
    """The item is left alone; the message says why."""


# Methods whose two copies are read again before a step that cannot be undone.
# similar, media_similar: you looked at or listened to both copies in Review.
CHECKED_METHODS = ("exact", "image", "media")
PROGRESS_SECONDS = 1.0

MARK_BATCH = 500
ARCHIVE_METHODS = {"archive_exact": "exact", "archive_similar": "similar"}


# -- the gate -------------------------------------------------------------------


def mnt_writable(mnt: Path) -> bool:
    """True when the container has at least one writable folder under ``mnt``."""
    return writable.current(mnt).any


def gate(conn: sqlite3.Connection, mnt: Path) -> dict:
    s = db.get_settings(conn)
    rw = _pkg().mnt_writable(mnt)
    wm = writable.current(mnt)
    return {"allowed": bool(s["allow_changes"]), "writable": rw, "open": bool(s["allow_changes"]) and rw,
            "direct_delete": bool(s["allow_direct_delete"]), "quarantine_days": int(s["quarantine_days"] or 0),
            "folders": wm.folders, "broad": rw and wm.broad, "where": wm}


def require_open(conn: sqlite3.Connection, mnt: Path) -> None:
    g = _pkg().gate(conn, mnt)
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
    from ..queries import suggested_rank as keeper_rank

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
    batch = _pkg().MARK_BATCH
    for i in range(0, len(group_ids), batch):
        groups = _members(conn, group_ids[i:i + batch])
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


def review_removals(conn: sqlite3.Connection, threshold: int,
                    only: tuple[bytes, bytes] | None = None) -> list[tuple[int, int | None]]:
    """(remove, keep) pairs from "Keep left" / "Keep right" decisions in Review,
    and (remove, None) for both photos of a "Remove both" decision."""
    from ..similar import FILES_WITH_IDENT, removals_from_decisions

    return removals_from_decisions(conn, "reviews", "similar_pairs", FILES_WITH_IDENT,
                                   "f.state = 'present' AND f.container_id = 0", "AND p.pdist <= :t",
                                   {"t": threshold}, only=only)


def all_review_removals(conn: sqlite3.Connection, settings: dict, threshold: int) -> list[tuple[int, int | None, str]]:
    """(remove, keep, method) from Review: similar photos and, with milestone 8,
    re-encoded songs and videos, each while its matching is on."""
    out: list[tuple[int, int | None, str]] = []
    if settings.get("similar_matching"):
        out += [(rm, keep, "similar") for rm, keep in review_removals(conn, threshold)]
    from .. import scanners

    if "media_similar" in scanners.methods(settings):
        from ..media_similar import removals

        out += [(rm, keep, "media_similar") for rm, keep in removals(conn)]
    return out


def mark_reviewed(conn: sqlite3.Connection, threshold: int, settings: dict | None = None) -> int:
    settings = settings or {"similar_matching": True}
    pairs = _pkg().all_review_removals(conn, settings, threshold)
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
    for r in conn.execute(q):  # noqa: S608 - MARKED_SQL constant + int(limit)/int(offset)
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
            out[-1]["why"] = _pkg().removal_skip(wm, "quarantine", out[-1]["path"], out[-1]["keep_path"], cache)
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
    for r in conn.execute(
        f"SELECT gm.group_id, mk.file_id FROM group_members gm JOIN marks mk ON mk.file_id = gm.file_id "  # noqa: S608 - "?" placeholders only (SC5)
        f"WHERE gm.group_id IN ({marks})", group_ids,
    ):
        out.setdefault(r[0], set()).add(r[1])
    return out


# -- path / preview / waiting checks ------------------------------------------------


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
    if mode == "hardlink" and keep and not wm.same_folder(src, keep):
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
    for r in conn.execute(MARKED_SQL + " WHERE f.state = 'present' AND f.container_id = 0"):  # noqa: S608 - MARKED_SQL constant (SC5)
        n += 1
        why = _pkg().removal_skip(wm, mode, _join(r["root_path"], r["dir"], r["name"]),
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
    from ..archive_index import LEAF_MEMBERS_OF_TOP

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
                                  WHERE hm.kind = h.kind AND hm.value = h.value AND {LEAF_MEMBERS_OF_TOP})""",  # noqa: S608 - named placeholders + LEAF_MEMBERS_OF_TOP constant (SC5)
                params))
    return need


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
    from ..archive_index import level_of, live_coverage, reaches, unreviewed_similar

    rows = conn.execute(
        """SELECT a.file_id, a.takeout_set, a.kind, a.error, a.unstored, a.members AS entries, a.media_members,
                  a.cov_exact, a.cov_image, a.cov_similar, f.size, f.mtime_ns, f.dir, f.name, r.disk,
                  r.path AS root_path, r.user_path
           FROM archives a CROSS JOIN files f ON f.id = a.file_id JOIN roots r ON r.id = f.root_id
           WHERE f.state = 'present' AND f.container_id = 0 AND r.enabled = 1
           ORDER BY r.user_path, f.dir, f.name""").fetchall()
    # CROSS JOIN: start from the few archives, not from every file (files_size trap).
    # Group ALL archive rows into sets before filtering by file_ids, so a partial
    # subset of a multi-part Takeout can never bypass the all-or-nothing rule.
    wanted = set(file_ids) if file_ids is not None else None
    raw_sets: dict[str, list[sqlite3.Row]] = {}
    for r in rows:
        raw_sets.setdefault(r["takeout_set"] or f"file:{r['file_id']}", []).append(r)
    out = []
    for raw_parts in raw_sets.values():
        if wanted is not None and not all(r["file_id"] in wanted for r in raw_parts):
            continue
        parts = []
        for r in raw_parts:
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
            parts.append(
                {**{k: r[k] for k in ("file_id", "takeout_set", "size", "mtime_ns", "dir", "name", "disk", "root_path",
                                      "user_path")},
                 "level": part_level, "members": members, "counts": counts, "error": error,
                 # Google's JSON files in a Takeout part are not counted (archive_index.not_counted)
                 "json_files": max(0, (r["entries"] or 0) - members) if r["takeout_set"] else 0,
                 "path": _join(r["root_path"], r["dir"], r["name"]),
                 "user": _join(r["user_path"], r["dir"], r["name"])})
        # A Takeout is removed as a whole or not at all. A part that holds only
        # Google's JSON files (no file to compare) goes with the rest of its set.
        if not any(p["members"] for p in parts):
            continue
        if all(not p["error"] and (reaches(p["level"], level) or (p["takeout_set"] and not p["members"]))
               for p in parts):
            out += parts
    return out
