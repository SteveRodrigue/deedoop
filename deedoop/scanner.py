"""Directory walk: keep the ``files`` table in step with the disks.

The walk only calls ``stat``; it never opens a file. A file whose size,
mtime and inode are unchanged keeps its stored hashes, so a rescan of an
unchanged disk is a directory walk and nothing else. Files that disappeared
are marked ``gone`` once their root was walked completely, then dropped from
the index with everything known about them (prune.py).
"""

from __future__ import annotations

import fnmatch
import os
import sqlite3
import stat
import time
from dataclasses import dataclass

from . import prune
from .control import Control, Status
from .db import Tx
from .names import escaped, is_clean

BATCH_SECONDS = 2.0
BATCH_ROWS = 5000


# The files of a folder that could not be opened, and of every folder below it.
# One range of the (root_id, dir, …) index, not a scan of the whole root: from
# "d" up to "d0" (as "0" comes right after "/"), then only "d" itself and what
# starts with "d/" (issue #80).
UNREADABLE_SQL = ("UPDATE files SET last_seen_run=? WHERE root_id=? AND dir >= ? AND dir < ? "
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
    """Buffers per-directory changes and commits them in batches."""

    def __init__(self, conn: sqlite3.Connection, root_id: int, run_id: int, batch_seconds: float = BATCH_SECONDS,
                 batch_rows: int = BATCH_ROWS):
        self.conn, self.root_id, self.run_id = conn, root_id, run_id
        self.batch_seconds, self.batch_rows = batch_seconds, batch_rows
        self.inserts: list[tuple] = []
        self.updates: list[tuple] = []
        self.touches: list[tuple] = []
        self.moves: list[tuple] = []  # same file, new device number
        self.touch_dirs: list[str] = []
        self.last = time.monotonic()

    def pending(self) -> int:
        return len(self.inserts) + len(self.updates) + len(self.touches) + len(self.moves)

    def maybe_flush(self) -> None:
        if self.pending() >= self.batch_rows or time.monotonic() - self.last > self.batch_seconds:
            self.flush()

    def flush(self) -> None:
        if not (self.pending() or self.touch_dirs):
            return
        c = self.conn
        with Tx(c):
            if self.updates:
                ids = [(u[-1],) for u in self.updates]
                c.executemany("DELETE FROM hashes WHERE file_id = ?", ids)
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
            for d in self.touch_dirs:
                # An unreadable folder: keep what we knew about it rather than
                # reporting its files as gone.
                if d:
                    c.execute(UNREADABLE_SQL, (self.run_id, self.root_id, d, d + "0", d, d + "/"))
                else:
                    c.execute(
                        "UPDATE files SET last_seen_run=? WHERE root_id=? AND state='present' AND container_id=0",
                        (self.run_id, self.root_id),
                    )
        self.inserts, self.updates, self.touches, self.moves, self.touch_dirs = [], [], [], [], []
        self.last = time.monotonic()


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
                res.unreadable_dirs += 1
                status.log("warn", f"{abs_dir}: cannot open folder ({e.strerror or type(e).__name__})")
                w.touch_dirs.append(rel_dir)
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
                w.touch_dirs.append(rel_dir)
                continue
            known = {
                r["name"]: r
                for r in conn.execute(
                    "SELECT id, name, size, mtime_ns, inode, dev, nlink FROM files "
                    "WHERE root_id=? AND dir=? AND container_id=0",
                    (root["id"], rel_dir),
                )
            }
            subdirs = []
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
                    if (k := known.get(e.name)) is not None:
                        w.touches.append((run_id, k["nlink"], k["id"]))
                    w.touch_dirs.append(rel)  # in case it is a folder
                    continue
                if stat.S_ISDIR(st.st_mode):
                    subdirs.append(rel)
                    continue
                if not stat.S_ISREG(st.st_mode):
                    continue  # symlinks, sockets, devices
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
                    w.moves.append((st.st_dev, run_id, st.st_nlink, k["id"]))
                else:
                    w.touches.append((run_id, st.st_nlink, k["id"]))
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
        with Tx(conn):
            conn.execute(
                "UPDATE files SET state='gone' WHERE root_id=? AND last_seen_run<? AND state='present' "
                "AND container_id=0",
                (root["id"], run_id),
            )
        # Only after the whole root was walked: a folder that could not be opened
        # kept its files above, and a stopped walk drops nothing.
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
