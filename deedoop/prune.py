"""Drop what the index knows about files that are no longer on disk.

People and other apps add and delete files on the server all the time. A walk
that went through a whole folder notes every file it did not find as gone
(scanner.py), and then this module deletes those rows. The foreign keys and
triggers take everything that hangs off a file with it: hashes, fingerprints,
photo and video details, archive members, similar pairs, groups and marks.

What is never dropped:

* Files on a disk that is missing, unmounted or failed. Such a disk's folders
  are not walked at all (or cannot be opened), so its files are never noted as
  gone; a disk whose share folder is empty is not trusted either (scanner.py).
* Files removed to the quarantine while that removal can still be undone: Undo
  puts the row back as it was, with its hashes, so nothing is read again.

Deletes run in small transactions, so a page or another disk's scan job never
waits long for the write lock (the index can be on an array disk).
"""

from __future__ import annotations

import logging
import os
import sqlite3
from collections.abc import Callable
from pathlib import Path

from . import dirty
from .db import Tx

log = logging.getLogger("deedoop.prune")

BATCH = 2000

# Files whose removal to the quarantine can still be undone are kept.
_GONE = """
    SELECT id FROM files WHERE root_id = ? AND state = 'gone' AND container_id = 0
      AND id NOT IN (SELECT ai.file_id FROM action_items ai JOIN actions a ON a.id = ai.action_id
                     WHERE a.kind = 'remove' AND a.mode = 'quarantine' AND a.purged_at IS NULL
                       AND a.undone_at IS NULL AND ai.status = 'done')
"""
_ALL = _GONE.replace("AND state = 'gone' ", "")
# An archive file that was read is parked, not dropped, until the archive phase
# has run: it may only have moved, and then its contents move with it instead
# of being read again (archive_index.move_archive). drop_parked drops the rest.
_PARK = " AND id NOT IN (SELECT file_id FROM archives)"
_PARKED = _GONE.replace("root_id = ? AND ", "") + " AND id IN (SELECT file_id FROM archives)"  # noqa: S608 - SC5: fixed text, no values


def _find_children(conn: sqlite3.Connection, parent_ids: list[int], limit: int) -> list[int]:
    """Return up to ``limit`` direct archive-member children of ``parent_ids``."""
    out: list[int] = []
    for i in range(0, len(parent_ids), 500):
        part = parent_ids[i:i + 500]
        marks = ",".join("?" * len(part))
        rows = conn.execute(
            f"SELECT id FROM files WHERE container_id != 0 AND container_id IN ({marks}) LIMIT ?",  # noqa: S608 - SC5: placeholders only
            (*part, limit - len(out)),
        ).fetchall()
        out.extend(r[0] for r in rows)
        if len(out) >= limit:
            break
    return out


def _delete_ids(conn: sqlite3.Connection, ids: list[int], batch: int = BATCH, *, mark_dirty: bool = True,
                checkpoint: Callable[[], None] | None = None) -> int:
    done = 0
    for i in range(0, len(ids), batch):
        chunk = ids[i:i + batch]
        # Delete child archive members in batches first so deleting archives
        # never cascades millions of member deletes in one transaction.
        while children := _find_children(conn, chunk, batch):
            _delete_ids(conn, children, batch, mark_dirty=mark_dirty, checkpoint=checkpoint)
        if checkpoint is not None:
            checkpoint()
        with Tx(conn):
            if mark_dirty:
                dirty.note_files(conn, chunk)
            conn.executemany("DELETE FROM files WHERE id = ?", [(x,) for x in chunk])
        done += len(chunk)
    return done


def drop_gone(conn: sqlite3.Connection, root_id: int, batch: int = BATCH) -> int:
    """Delete the files of a root that a complete walk found gone (and those
    noted gone before this version, or by a change), except undoable removals.
    Their archive members, hashes and the rest go with them. Returns how many
    files on disk were dropped."""
    ids = [r[0] for r in conn.execute(_GONE + _PARK, (root_id,))]
    return _delete_ids(conn, ids, batch)


def drop_parked(conn: sqlite3.Connection, batch: int = BATCH) -> int:
    """Drop the archive files a walk found gone that did not turn up anywhere
    else (see _PARK), with their members. Returns how many."""
    ids = [r[0] for r in conn.execute(_PARKED)]
    return _delete_ids(conn, ids, batch)


def vanished_roots(conn: sqlite3.Connection, mnt: Path) -> list[sqlite3.Row]:
    """Scan folders that are gone from a disk that is still there: a share was
    deleted from that disk (or the mover took everything off it), or a custom
    folder was deleted. Only a disk that is mounted and holds something counts:
    an unmounted Unraid disk or device leaves no folder, or an empty one, and
    its files must be kept. Share folders still selected are walked instead."""
    from .discovery import list_disks

    disks = {d.name: d.path for d in list_disks(mnt)}
    out = []
    for r in conn.execute("SELECT * FROM roots WHERE (source = 'share' AND enabled = 0) OR source = 'custom'"):
        disk = disks.get(r["disk"])
        if disk is None or not _holds_something(disk):
            continue
        try:
            os.lstat(r["path"])
        except FileNotFoundError:
            out.append(r)
        except OSError:
            continue  # unreadable is not gone
    return out


def _holds_something(path: Path) -> bool:
    try:
        with os.scandir(path) as it:
            return next(it, None) is not None
    except OSError:
        return False


def drop_root(conn: sqlite3.Connection, root: sqlite3.Row, batch: int = BATCH, *, delete_root: bool = False,
              checkpoint: Callable[[], None] | None = None) -> int:
    """Forget the files of a vanished or removed root, a batch at a time,
    except undoable removals. A share's root (or any root when ``delete_root``
    is True) goes too once empty; a vanished custom folder stays in Setup, as
    the admin added it. Returns the files on disk dropped."""
    ids = [r[0] for r in conn.execute(_ALL, (root["id"],))]
    n = _delete_ids(conn, ids, batch, checkpoint=checkpoint)
    if (root["source"] == "share" or delete_root) and not conn.execute(
            "SELECT 1 FROM files WHERE root_id = ? LIMIT 1", (root["id"],)).fetchone():
        with Tx(conn):
            conn.execute("DELETE FROM roots WHERE id = ?", (root["id"],))
    return n


def drop_orphans(conn: sqlite3.Connection) -> dict[str, int]:
    """After a scan: archive members whose archive row is gone (members of an
    archive inside an archive, which the delete trigger does not reach), and
    review decisions about photos, songs or videos that no file has any more."""
    out = {"members": 0}
    # Found first, then deleted in small transactions like drop_gone, so the
    # write lock is never held over every archive member at once (issue #81).
    # Each round reaches one more level of archives inside archives.
    while ids := [r[0] for r in conn.execute(
            """SELECT id FROM files WHERE container_id != 0
                 AND NOT EXISTS (SELECT 1 FROM files c WHERE c.id = files.container_id)""")]:
        out["members"] += _delete_ids(conn, ids, mark_dirty=False)
    # A decision is stored against the photos' image-data hash (or content hash),
    # and for songs and videos against their key, so it survives renames and moves.
    with Tx(conn):
        out["reviews"] = conn.execute(
            """DELETE FROM reviews WHERE NOT EXISTS (SELECT 1 FROM hashes h WHERE h.kind IN ('img_exact', 'blake3')
                                                     AND h.value = reviews.key_a)
                                      OR NOT EXISTS (SELECT 1 FROM hashes h WHERE h.kind IN ('img_exact', 'blake3')
                                                     AND h.value = reviews.key_b)""").rowcount
        out["media_reviews"] = conn.execute(
            """DELETE FROM media_reviews WHERE NOT EXISTS (SELECT 1 FROM hashes h WHERE h.kind = 'mkey'
                                                           AND h.value = media_reviews.key_a)
                                            OR NOT EXISTS (SELECT 1 FROM hashes h WHERE h.kind = 'mkey'
                                                           AND h.value = media_reviews.key_b)""").rowcount
    return out


def drop_orphan_thumbnails(conn: sqlite3.Connection, folder: Path) -> int:
    """Delete cached thumbnails and video stills of files the index no longer
    has (named ``<file id>-<mtime>-<size>.jpg``). deedoop's own cache, never /mnt."""
    found: dict[int, list[str]] = {}
    for dirpath, _, names in os.walk(folder):
        for n in names:
            head = n.split("-", 1)[0]
            if n.endswith(".jpg") and head.isdigit():
                found.setdefault(int(head), []).append(os.path.join(dirpath, n))
    ids = list(found)
    known: set[int] = set()
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        known.update(r[0] for r in conn.execute(
            f"SELECT id FROM files WHERE id IN ({','.join('?' * len(chunk))})", chunk))  # noqa: S608 - SC5: placeholders only
    removed = 0
    for fid in set(ids) - known:
        for p in found[fid]:
            try:
                Path(p).unlink(missing_ok=True)  # SC2 covers /mnt; this is deedoop's own cache in /config
                removed += 1
            except OSError:
                continue
    return removed
