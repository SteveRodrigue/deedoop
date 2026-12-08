"""Directory walk: keep the ``files`` table in step with the disks.

The walk only calls ``stat``; it never opens a file. A file whose size,
mtime and inode are unchanged keeps its stored hashes and is not written at
all, so a rescan of an unchanged disk is a directory walk that reads each
folder's rows and writes nothing. Each folder that could be read is compared
with what the index knows of it: files and subfolders that disappeared are
marked ``gone``, and once their root was walked completely they are dropped
from the index with everything known about them (prune.py). A folder that
cannot be read is left as the index knows it.
"""

from __future__ import annotations

import fnmatch
import os
import sqlite3
import stat
import time
from collections.abc import Iterator
from dataclasses import dataclass

from . import dirty, prune
from .control import Control, Status
from .db import Tx
from .names import escaped, is_clean

BATCH_SECONDS = 2.0
BATCH_ROWS = 5000


# Every file in folder d of a root and in every folder below it: one range of
# the (root_id, dir, …) index, not a scan of the whole root: from "d" up to
# "d0" (as "0" comes right after "/"), then only "d" itself and what starts
# with "d/" (issue #80). Used to drop the files of a folder that is gone.
FOLDER_GONE_SQL = ("UPDATE files SET state='gone' WHERE root_id=? AND dir >= ? AND dir < ? "
                   "AND (dir = ? OR dir >= ?) AND state='present' AND container_id=0")


@dataclass
class WalkResult:
    files: int = 0
    bytes: int = 0
    dirs: int = 0
    new: int = 0
    changed: int = 0
    unreadable_dirs: int = 0
    dropped: int = 0      # files no longer on disk, dropped from the index
    gone: int = 0         # files and folders this walk found gone (dropped at its end)
    moved: int = 0        # same file, new device number (or back from gone)
    kept_empty: bool = False  # the folder was empty: its files were kept (an unmounted disk?)
    complete: bool = False


QUARANTINE_DIR = ".deedoop-quarantine"


class Excluder:
    def __init__(self, patterns: list[str]):
        self.patterns = [p.strip().strip("/") for p in patterns if p.strip()]

    def __call__(self, name: str, rel: str) -> bool:
        if name == QUARANTINE_DIR:
            return True  # deedoop's own quarantine is never indexed
        for p in self.patterns:
            if fnmatch.fnmatchcase(name, p) or fnmatch.fnmatchcase(rel, p):
                return True
        return False


def ext_of(name: str) -> str:
    base, dot, ext = name.rpartition(".")
    return ext.lower() if dot and base and len(ext) <= 12 else ""


class _Writer:
    """Buffers per-directory changes and commits them in batches. Only what
    changed is written (frugal rule, 2026-12-08): new files, changed ones,
    moved ones, and files and folders found gone. An unchanged file is not
    written at all; 0.43 wrote every file's row at every scan, about 2M row
    updates on Steve's index. Before a change, dirty.py notes the keys of the
    groups the files are in, so the scan's end rebuilds only those."""

    def __init__(self, conn: sqlite3.Connection, root_id: int, run_id: int, batch_seconds: float = BATCH_SECONDS,
                 batch_rows: int = BATCH_ROWS):
        self.conn, self.root_id, self.run_id = conn, root_id, run_id
        self.batch_seconds, self.batch_rows = batch_seconds, batch_rows
        self.inserts: list[tuple] = []
        self.updates: list[tuple] = []
        self.touches: list[tuple] = []  # back from gone, or another link count: (run, nlink, id)
        self.moves: list[tuple] = []  # same file, new device number
        self.gone: list[int] = []     # files not found in a folder that was read
        self.gone_dirs: list[str] = []  # folders the index knows that are no longer there
        self.last = time.monotonic()

    def pending(self) -> int:
        return (len(self.inserts) + len(self.updates) + len(self.touches) + len(self.moves) + len(self.gone)
                + len(self.gone_dirs))

    def maybe_flush(self) -> None:
        if self.pending() >= self.batch_rows or time.monotonic() - self.last > self.batch_seconds:
            self.flush()

    def flush(self) -> None:
        if not self.pending():
            return
        c = self.conn
        with Tx(c):
            touched = [u[-1] for u in self.updates] + [m[-1] for m in self.moves] + [t[-1] for t in self.touches] \
                + self.gone
            dirty.note_files(c, touched)  # before: the keys of the groups they are in now
            for d in self.gone_dirs:
                dirty.note_folder(c, self.root_id, d)
            if self.inserts:
                dirty.flag(c, dirty.FILES)
            if self.updates:
                ids = [(u[-1],) for u in self.updates]
                c.executemany("DELETE FROM hashes WHERE file_id = ?", ids)
                # Pairs were found from the old content's fingerprints.
                for table in ("similar_pairs", "media_pairs"):
                    c.executemany(f"DELETE FROM {table} WHERE a = ?", ids)  # noqa: S608 - SC5: fixed names
                    c.executemany(f"DELETE FROM {table} WHERE b = ?", ids)  # noqa: S608 - SC5: fixed names
                c.executemany(
                    "UPDATE files SET size=?, mtime_ns=?, dev=?, inode=?, nlink=?, ext=?, "
                    "state='present', last_seen_run=?, error=NULL WHERE id=?",
                    self.updates,
                )
            if self.inserts:
                c.executemany(
                    "INSERT INTO files(root_id, dir, name, size, mtime_ns, dev, inode, nlink, ext, last_seen_run) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?)",
                    self.inserts,
                )
            if self.touches:
                c.executemany(
                    "UPDATE files SET last_seen_run=?, state='present', nlink=? WHERE id=?", self.touches
                )
            if self.moves:
                c.executemany(
                    "UPDATE files SET dev=?, last_seen_run=?, state='present', nlink=? WHERE id=?", self.moves
                )
            if self.gone:
                c.executemany("UPDATE files SET state='gone' WHERE id=? AND state='present'",
                              [(x,) for x in self.gone])
            for d in self.gone_dirs:
                c.execute(FOLDER_GONE_SQL, (self.root_id, d, d + "0", d, d + "/"))
        self.inserts, self.updates, self.touches, self.moves, self.gone, self.gone_dirs = [], [], [], [], [], []
        self.last = time.monotonic()


def known_subfolders(conn: sqlite3.Connection, root_id: int, rel_dir: str) -> Iterator[str]:
    """Names of the folders right inside ``rel_dir`` that the index has files in.

    A skip scan of the (root_id, dir, …) index: one or two lookups per folder,
    never the rows of the folders below. Dirs sort byte by byte, so a sibling
    such as "a-2" (and its own subfolders) comes between "a" and "a/x"; once
    a dir below a folder shows up, everything up to "<folder>0" ('0' follows
    '/') is skipped."""
    prefix = f"{rel_dir}/" if rel_dir else ""
    upper = f"{rel_dir}0" if rel_dir else None
    bound = " AND dir < ?" if upper is not None else ""
    key, op = prefix, ">"
    named: set[str] = set()  # one folder's subfolders: bounded by what one folder holds
    while True:
        args: list = [root_id, key] + ([upper] if upper is not None else [])
        row = conn.execute(f"SELECT dir FROM files WHERE root_id = ? AND dir {op} ?{bound} AND container_id = 0 "  # noqa: S608 - SC5: fixed text
                           "ORDER BY dir LIMIT 1", args).fetchone()
        if row is None:
            return
        d = row[0]
        if not d.startswith(prefix) or (not prefix and not d):
            return
        child = d[len(prefix):].split("/", 1)[0]
        if child not in named:
            yield child
            named.add(child)
        if d == prefix + child:
            key, op = d, ">"
        else:
            key, op = prefix + child + "0", ">="


def walk_root(
    conn: sqlite3.Connection,
    root: sqlite3.Row,
    run_id: int,
    excluder: Excluder,
    control: Control,
    status: Status,
    batch_seconds: float = BATCH_SECONDS,
    batch_rows: int = BATCH_ROWS,
) -> WalkResult:
    disk = root["disk"]
    res = WalkResult()
    w = _Writer(conn, root["id"], run_id, batch_seconds, batch_rows)
    stack = [""]
    base = root["path"]
    status.disk(disk, current=base)
    reported = (0, 0, 0, 0, 0)
    try:
        while stack:
            control.checkpoint()
            rel_dir = stack.pop()
            abs_dir = os.path.join(base, rel_dir) if rel_dir else base
            try:
                with os.scandir(abs_dir) as it:
                    entries = list(it)
            except OSError as e:
                # Not read, so not compared: its files stay as the index knows them.
                res.unreadable_dirs += 1
                status.log("warn", f"{abs_dir}: cannot open folder ({e.strerror or type(e).__name__})")
                continue
            if not rel_dir and not entries and root["source"] == "custom" and _knows_files(conn, root["id"]):
                # A custom folder (often a whole unassigned device or remote share)
                # is empty but the index has files in it. A device that is not
                # mounted leaves its empty mount folder behind, and forgetting its
                # files would mean reading them all again when it comes back: they
                # are kept until the folder holds something. (A share folder of an
                # unmounted Unraid disk is not there at all, so it cannot be opened
                # and its files are kept above; an empty one really was emptied.)
                res.kept_empty = True
                status.log("warn", f"{abs_dir}: the folder is empty, so its files stay in the index in case "
                                   "its disk is not mounted; they are dropped once it holds files again or is deleted")
                continue
            known = {
                r["name"]: r
                for r in conn.execute(
                    "SELECT id, name, size, mtime_ns, inode, dev, nlink, state FROM files "
                    "WHERE root_id=? AND dir=? AND container_id=0",
                    (root["id"], rel_dir),
                )
            }
            subdirs = []
            seen: set[str] = set()  # names still there: files, folders, and what could not be read
            for e in entries:
                if not is_clean(e.name):
                    # SC7/SC2: a name in an old encoding (Latin-1 from a Windows backup) cannot be
                    # stored as it is, and a readable copy would not lead back to this file, so it
                    # is left out (a folder with all it holds) rather than stopping the disk.
                    shown = escaped(os.path.join(abs_dir, e.name))
                    status.log("warn", f"{shown}: skipped, its name is not valid UTF-8 (rename it to include it)")
                    continue
                rel = f"{rel_dir}/{e.name}" if rel_dir else e.name
                if excluder(e.name, rel):
                    continue
                try:
                    st = e.stat(follow_symlinks=False)
                except OSError as err:
                    # Not gone, just not readable now (a disk error, say): keep
                    # what the index knows, as for a folder that can't be opened,
                    # rather than dropping it and reading it all again (issue #85).
                    res.unreadable_dirs += 1
                    status.log("warn", f"{escaped(os.path.join(abs_dir, e.name))}: cannot read it "
                                       f"({err.strerror or type(err).__name__}); kept as it was")
                    seen.add(e.name)  # a file or a folder: kept either way
                    continue
                if stat.S_ISDIR(st.st_mode):
                    subdirs.append(rel)
                    seen.add(e.name)
                    continue
                if not stat.S_ISREG(st.st_mode):
                    continue  # symlinks, sockets, devices
                seen.add(e.name)
                res.files += 1
                res.bytes += st.st_size
                if res.files % REPORT_EVERY == 0:  # a big folder still shows progress
                    reported = _report(status, disk, abs_dir, res, reported)
                k = known.get(e.name)
                if k is None:
                    res.new += 1
                    w.inserts.append(
                        (root["id"], rel_dir, e.name, st.st_size, st.st_mtime_ns, st.st_dev,
                         st.st_ino, st.st_nlink, ext_of(e.name), run_id)
                    )
                elif (k["size"], k["mtime_ns"], k["inode"]) != (st.st_size, st.st_mtime_ns, st.st_ino):
                    res.changed += 1
                    w.updates.append(
                        (st.st_size, st.st_mtime_ns, st.st_dev, st.st_ino, st.st_nlink,
                         ext_of(e.name), run_id, k["id"])
                    )
                elif k["dev"] != st.st_dev:
                    # Same size, time and inode on a disk that came back with another
                    # device number (btrfs, ZFS): the same file. Keep its hashes and
                    # archive contents, only note the new number (hard links use it).
                    res.moved += 1
                    w.moves.append((st.st_dev, run_id, st.st_nlink, k["id"]))
                elif k["state"] != "present" or k["nlink"] != st.st_nlink:
                    # Back after being noted gone, or hard-linked since: a small write.
                    res.moved += k["state"] != "present"
                    w.touches.append((run_id, st.st_nlink, k["id"]))
                # else: unchanged, nothing to write
            # What the index knows of this folder that is no longer in it.
            for name, k in known.items():
                if name not in seen and k["state"] == "present":
                    w.gone.append(k["id"])
                    res.gone += 1
            for child in known_subfolders(conn, root["id"], rel_dir):
                if child not in seen:
                    w.gone_dirs.append(f"{rel_dir}/{child}" if rel_dir else child)
                    res.gone += 1
            stack.extend(sorted(subdirs, reverse=True))
            res.dirs += 1
            w.maybe_flush()
            reported = _report(status, disk, abs_dir, res, reported)
        w.flush()
        res.complete = True
    finally:
        try:
            w.flush()
        except sqlite3.Error:
            pass
    if res.complete:
        # Only after the whole root was walked: a stopped walk drops nothing
        # (what it noted gone is dropped by the next complete one).
        res.dropped = prune.drop_gone(conn, root["id"])
        with Tx(conn):
            conn.execute(
                "UPDATE roots SET last_scan_job=?, last_scan_at=? WHERE id=?",
                (run_id, time.time(), root["id"]),
            )
    return res


def _knows_files(conn: sqlite3.Connection, root_id: int) -> bool:
    return conn.execute("SELECT 1 FROM files WHERE root_id = ? AND state = 'present' AND container_id = 0 LIMIT 1",
                        (root_id,)).fetchone() is not None


REPORT_EVERY = 500


def _report(status: Status, disk: str, current: str, res: WalkResult, last: tuple) -> tuple:
    now = (res.files, res.new, res.changed, res.bytes, res.dirs)
    for key, a, b in zip(("walked", "new", "changed", "walked_bytes", "walked_dirs"), now, last, strict=True):
        if a != b:
            status.add(disk, key, a - b)
    status.disk(disk, current=current)
    return now
