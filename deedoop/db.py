"""SQLite index: schema, connections and settings.

The index is one SQLite file in WAL mode. Each thread opens its own
connection with :func:`connect`. The schema follows the design doc; tables
that later milestones fill (``media``, ``sidecars``, ``reviews``,
``actions``) are created when those milestones land, through
``MIGRATIONS``.
"""

from __future__ import annotations

import contextlib
import copy
import json
import logging
import os
import re
import sqlite3
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import heartbeat, indexpace, review_sort

# -- upgrades that run in batches ---------------------------------------------
# A step that rewrites much of a big index (millions of rows, gigabytes of song
# fingerprints) used to run as one transaction: on an array disk it took hours,
# the write-ahead log grew by gigabytes, the waiting page showed no progress, and
# a restart threw everything away (v0.30.1, found live on ~2.6M files). Such a
# step is a Batched: a setup that is safe to run again, then batches that each
# commit and can stop at any point, then a last transaction that also sets the
# version. A restart in the middle picks up where the last batch stopped.


@dataclass
class Progress:
    """What the upgrade is doing, for the waiting page (web/startup.py)."""

    step: int = 0          # 1-based step of this upgrade
    steps: int = 0         # steps this upgrade runs
    version: int = 0       # the database version the step brings it to
    label: str = ""
    unit: str = ""         # what done and total count, e.g. "files"
    done: int = 0          # work done in this step, out of total (0: no count)
    total: int = 0
    started: float = 0.0   # time.monotonic() when the step's batches started
    warning: str = ""      # e.g. little free space
    detail: str = ""       # what part of the step runs now, e.g. "Building index 2 of 6"
    detail_started: float = 0.0

    @property
    def active(self) -> bool:
        return self.steps > 0

    def reset(self) -> None:
        self.__dict__.update(Progress().__dict__)

    def percent(self) -> float | None:
        return min(100.0, 100.0 * self.done / self.total) if self.total > 0 else None


PROGRESS = Progress()


def _part(log: logging.Logger, text: str) -> None:
    """A new part of the running step: on the waiting page and in the log."""
    PROGRESS.detail, PROGRESS.detail_started = text, time.monotonic()
    if PROGRESS.active:
        log.warning("%s", text)


@dataclass(frozen=True)
class Batched:
    name: str
    label: str
    setup: str | Callable[[sqlite3.Connection], None]   # safe to run again, one transaction
    batches: Callable[[sqlite3.Connection, logging.Logger], None]
    after: str                                           # with the version, one transaction
    unit: str = ""                                       # what its progress counts


# Ids per batch. A fingerprint is ~8 KB on disk (its row and an overflow page),
# so a batch writes a few tens of MB at most and the log is folded in after it.
FINGERPRINT_BATCH_IDS = 4000
PAIR_BATCH_IDS = 20000


def _batch_ranges(lo: int, hi: int, step: int):
    """(after, upto] ranges from ``lo`` to ``hi``, ``step`` ids each."""
    while lo < hi:
        yield lo, min(hi, lo + step)
        lo += step


def _report(log: logging.Logger, done: int, total: int, last: list[int]) -> None:
    """Keep PROGRESS up to date and log every 10%, for the container log."""
    PROGRESS.done, PROGRESS.total = done, total
    pct = PROGRESS.percent()
    if pct is not None and int(pct // 10) > last[0]:
        last[0] = int(pct // 10)
        log.warning("%s: %d%% (%s of %s)", PROGRESS.label, int(pct), f"{done:,}", f"{total:,}")


def _sort_columns(conn: sqlite3.Connection) -> None:
    for table in ("similar_pairs", "media_pairs"):
        have = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        for col, typ in (("sort_size", "INTEGER"), ("sort_name", "TEXT"), ("sort_folder", "TEXT"), ("sort_date", "TEXT")):
            if col not in have:  # a restart in the middle already added it
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typ}")


def _fill_sort_keys(conn: sqlite3.Connection, log: logging.Logger) -> None:
    """The Review sort keys, by ranges of the left file's id (the primary key's
    order). Pairs filled before a restart are skipped (sort_size is set)."""
    jobs = []
    for table, fill in (("similar_pairs", review_sort.FILL_SIMILAR), ("media_pairs", review_sort.FILL_MEDIA)):
        lo, hi = conn.execute(f"SELECT MIN(a), MAX(a) FROM {table}").fetchone()
        if hi is not None:
            jobs.append((table, fill, lo - 1, hi))
    total, done, last = sum(hi - lo for _, _, lo, hi in jobs), 0, [-1]
    for table, fill, lo, hi in jobs:
        sql = fill + f" AND {table}.a > ? AND {table}.a <= ? AND {table}.sort_size IS NULL"
        for after, upto in _batch_ranges(lo, hi, PAIR_BATCH_IDS):
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(sql, (after, upto))
            conn.execute("COMMIT")
            done += upto - after
            _report(log, done, total, last)


def _move_fingerprints(conn: sqlite3.Connection, log: logging.Logger) -> None:
    """Copy song and video fingerprints from hashes to fingerprints and delete
    them from hashes, a range of file ids per transaction, in the primary key's
    order: the rows come off the disk in order, are appended to fingerprints in
    order, and their pages are still cached when they are deleted. The setup
    dropped hashes_kind_value, so deleting them touches nothing else.

    A restart in the middle starts after the last file id already moved: each
    batch's copy and delete commit together."""
    start = conn.execute("SELECT COALESCE(MAX(file_id), 0) FROM fingerprints").fetchone()[0]
    end = conn.execute("SELECT COALESCE(MAX(file_id), 0) FROM hashes").fetchone()[0]
    first = start
    PROGRESS.done, PROGRESS.total = 0, max(0, end - first)
    if end <= start:
        return
    if start:
        log.warning("Picking up the fingerprint move where it stopped (file id %d of %d)", start, end)
    copy = ("INSERT OR IGNORE INTO fingerprints(file_id, kind, value) SELECT file_id, kind, value FROM hashes "
            "WHERE file_id > ? AND file_id <= ? AND kind IN ('afp', 'vfp')")
    drop = "DELETE FROM hashes WHERE file_id > ? AND file_id <= ? AND kind IN ('afp', 'vfp')"
    last = [-1]
    for after, upto in _batch_ranges(start, end, FINGERPRINT_BATCH_IDS):
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(copy, (after, upto))
        conn.execute(drop, (after, upto))
        conn.execute("COMMIT")
        _report(log, upto - first, end - first, last)


LEAN_PAIRS_TABLE = """
    CREATE TABLE IF NOT EXISTS similar_pairs_lean (
        a            INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
        b            INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
        pdist        INTEGER NOT NULL,          -- pHash Hamming distance
        ddist        INTEGER NOT NULL,          -- dHash Hamming distance
        sort_size    INTEGER,                   -- Review sort keys (review_sort.py):
        sort_name    TEXT,                      -- only on pairs of two loose photos,
        sort_folder  TEXT,                      -- the ones Review shows
        sort_date    TEXT,
        PRIMARY KEY (a, b)
    ) WITHOUT ROWID
"""
LEAN_PAIRS_BATCH_IDS = 20000


# The similar-photo pairs' indexes since the lean pairs. Their names are new
# (review_sort.prefix): the old ones stay with the table set aside.
PAIR_INDEXES = ("CREATE INDEX IF NOT EXISTS sp_b ON similar_pairs(b);\n"
                "CREATE INDEX IF NOT EXISTS sp_dist ON similar_pairs(pdist, ddist, a, b);\n"
                + review_sort.index_sql("similar_pairs", keyed_only=True))
OLD_PAIRS = "similar_pairs_old"
_FILES_FK = re.compile(r"\s+REFERENCES\s+files\s*\(\s*id\s*\)\s+ON\s+DELETE\s+CASCADE", re.IGNORECASE)


def _set_old_pairs_aside(conn: sqlite3.Connection) -> None:
    """Swap in the lean table and set the old one aside, untouched, instead of
    dropping it (2026-12-16). SQLite throws a table or an index away in
    one step it cannot pause, reading every page: the old pairs' 7 GB took over
    12 hours through /mnt/user and the server stopped answering. Setting it
    aside reads and writes only the schema, a few pages.

    The old table keeps its six indexes and their names, so nothing changes in
    its pages. Its links to ``files`` are taken out of its definition (SQLite's
    documented way to remove a constraint, which leaves the stored rows as they
    are): otherwise every file deleted would also delete its old pairs and
    update all six old indexes. Renames run in legacy mode, so the triggers and
    other tables that name ``similar_pairs`` keep naming the live table.
    An old table with no rows at all (a new index) is dropped: that is instant."""
    conn.execute("PRAGMA legacy_alter_table=ON")
    try:
        conn.execute("BEGIN IMMEDIATE")
        for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = 'similar_pairs' "
                                    "AND name LIKE 'sp\\_%' ESCAPE '\\'").fetchall():
            # only an index made new and then rewound (tests) has these names on the old table
            conn.execute(f"DROP INDEX {name}")  # SC5: a name from the schema, ours
        conn.execute(f"ALTER TABLE similar_pairs RENAME TO {OLD_PAIRS}")
        conn.execute("ALTER TABLE similar_pairs_lean RENAME TO similar_pairs")
        sql = conn.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?", (OLD_PAIRS,)).fetchone()[0]
        bare = _FILES_FK.sub("", sql)
        if bare != sql:
            version = conn.execute("PRAGMA schema_version").fetchone()[0]
            conn.execute("PRAGMA writable_schema=ON")
            try:
                conn.execute("UPDATE sqlite_master SET sql = ? WHERE type = 'table' AND name = ?", (bare, OLD_PAIRS))
                conn.execute(f"PRAGMA schema_version={int(version) + 1}")  # SC5: an integer we read
            finally:
                conn.execute("PRAGMA writable_schema=OFF")
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.execute("PRAGMA legacy_alter_table=OFF")
    if not conn.execute(f"SELECT 1 FROM {OLD_PAIRS} LIMIT 1").fetchone():  # SC5: our own name
        conn.execute(f"DROP TABLE {OLD_PAIRS}")


def _lean_pairs_setup(conn: sqlite3.Connection) -> None:
    """The new table, only before the copy starts: while the old table still
    has its folder index over every pair (no WHERE). A restart later on (the
    old indexes partly dropped, the table replaced, the new indexes partly
    built, also by 0.46.0) never starts the copy again. 0.46.0 and 0.47.0
    stopped while dropping the old indexes leave the copy done and the old
    table with some of them: the swap goes on from there."""
    old = conn.execute("SELECT sql FROM sqlite_master WHERE type = 'index' AND name = 'similar_pairs_folder' "
                       "AND tbl_name = 'similar_pairs'").fetchone()
    if old and "WHERE" not in (old[0] or "").upper():
        conn.execute(LEAN_PAIRS_TABLE)


def _lean_pairs(conn: sqlite3.Connection, log: logging.Logger) -> None:
    """Copy the similar-photo pairs to a table where only the pairs Review shows
    (two loose photos) keep their sort keys, swap it in and set the old table
    aside (:func:`_set_old_pairs_aside`, never dropped: that cannot be paced),
    then build the new table's indexes, the sort ones over keyed pairs only.

    The copy goes in key order, a range of ``a`` per transaction, so it reads
    the old table front to back and appends to the new one; a restart carries
    on after the last ``a`` copied. Which files are loose comes from a bitmap
    of the archive members' ids (one byte per file id: 10 MB for 10M files),
    read once from the members-only index. Foreign keys are off meanwhile: the
    pairs are copied as they are, without looking up both files of each.
    The indexes are sorted in temporary files next to the index (never in
    memory, safe-first rule), as the one full compaction does (compact.py)."""
    import numpy as np

    conn.execute("PRAGMA foreign_keys=OFF")
    try:
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'similar_pairs_lean'").fetchone():
            start = conn.execute("SELECT COALESCE(MAX(a), -1) FROM similar_pairs_lean").fetchone()[0]
            end = conn.execute("SELECT COALESCE(MAX(a), -1) FROM similar_pairs").fetchone()[0]
            if start < end:  # a copy done before a stop needs no list of members
                top = conn.execute("SELECT COALESCE(MAX(id), 0) FROM files").fetchone()[0]
                member = np.zeros(top + 1, dtype=bool)
                _part(log, "Listing the files inside archives (their pairs lose their sort keys)")
                seen = [0]
                with heartbeat.ticking(log, PROGRESS.detail, detail=lambda: f"{seen[0]:,} files listed"):
                    cur = conn.execute("SELECT id FROM files WHERE container_id != 0")
                    while rows := cur.fetchmany(100_000):
                        member[np.fromiter((r[0] for r in rows), dtype=np.int64, count=len(rows))] = True
                        seen[0] += len(rows)
                        PROGRESS.detail = f"Listing the files inside archives: {seen[0]:,} so far"
                log.warning("%s files inside archives listed", f"{seen[0]:,}")
                conn.create_function("deedoop_loose", 1,
                                     lambda i: int(i is not None and (i > top or not member[i])), deterministic=True)
                first = start
                PROGRESS.unit = "photo ids"
                _part(log, "Copying the pairs to the smaller table")
                copy = """INSERT INTO similar_pairs_lean(a, b, pdist, ddist, sort_size, sort_name, sort_folder, sort_date)
                          SELECT a, b, pdist, ddist, CASE WHEN k THEN sort_size END, CASE WHEN k THEN sort_name END,
                                 CASE WHEN k THEN sort_folder END, CASE WHEN k THEN sort_date END
                          FROM (SELECT *, deedoop_loose(a) AND deedoop_loose(b) AS k FROM similar_pairs
                                WHERE a > ? AND a <= ? ORDER BY a, b)"""
                last = [-1]
                for after, upto in _batch_ranges(start, end, LEAN_PAIRS_BATCH_IDS):
                    conn.execute("BEGIN IMMEDIATE")
                    conn.execute(copy, (after, upto))
                    conn.execute("COMMIT")
                    _report(log, upto - first, end - first, last)
                    shrink_wal(conn, wait_ms=0, truncate=False)
                PROGRESS.done, PROGRESS.total = 0, 0
            _part(log, "Setting the old pairs table aside (not dropped: that cannot be paced)")
            _set_old_pairs_aside(conn)
            shrink_wal(conn, wait_ms=1000)
        PROGRESS.label = "Building the pairs' indexes again"
        if PROGRESS.active:
            log.warning("%s", PROGRESS.label)
        tmp = str(Path(_index_path(conn)).parent.resolve()).replace("'", "''")
        conn.execute(f"PRAGMA temp_store_directory = '{tmp}'")  # SC5: our own path, quotes doubled
        conn.execute("PRAGMA temp_store=FILE")
        try:
            stmts = _split(PAIR_INDEXES)
            for n, stmt in enumerate(stmts, 1):  # one index per transaction: a restart keeps those built
                name = stmt.split()[5] if stmt.upper().startswith("CREATE INDEX IF NOT EXISTS") else ""
                if name and conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'index' AND name = ?",
                                         (name,)).fetchone():
                    continue  # built before a stop
                _part(log, f"Building index {n} of {len(stmts)} ({name})")
                indexpace.wait_for_calm(force=True)
                with heartbeat.ticking(log, PROGRESS.detail, detail=indexpace.describe_activity):
                    conn.execute("BEGIN IMMEDIATE")
                    conn.execute(stmt)
                    conn.execute("COMMIT")
                # its pages go from the log to the index now (at most the index's size, ~0.5 GB
                # for the biggest), and are paid for before the next one starts
                shrink_wal(conn, wait_ms=1000)
                indexpace.charge(_index_path(conn))
        finally:
            conn.execute("PRAGMA temp_store=MEMORY")
    finally:
        conn.execute("PRAGMA foreign_keys=ON")


def free_space_needed(path: Path | str) -> int:
    """Bytes the fingerprint move needs free next to the index: the rebuilt
    hashes_kind_value index (a fifth of the file at most, once the fingerprints
    are out of hashes) and a few batches of write-ahead log. Freed pages are
    reused, so the fingerprints themselves need no extra room."""
    try:
        size = Path(path).stat().st_size
    except OSError:
        size = 0
    return size // 5 + (512 << 20)


def free_space(path: Path | str) -> int | None:
    try:
        st = os.statvfs(Path(path).parent)
    except OSError:
        return None
    return st.f_bavail * st.f_frsize


def _check_free_space(path: Path | str, log: logging.Logger) -> None:
    need, free = free_space_needed(path), free_space(path)
    if free is not None and free < need:
        PROGRESS.warning = (f"Only {free / 1e9:.1f} GB is free next to the index; this step may need about "
                            f"{need / 1e9:.1f} GB. If the disk fills up, the upgrade stops without losing what "
                            "it has done: free some space and restart the container to carry on.")
        log.warning("%s", PROGRESS.warning)


def _run_batched(conn: sqlite3.Connection, path: Path | str, m: Batched, version: int, log: logging.Logger) -> None:
    if m.name in ("fingerprints", "lean_pairs") and PROGRESS.active:
        _check_free_space(path, log)
    conn.execute("BEGIN IMMEDIATE")
    if isinstance(m.setup, str):
        for stmt in _split(m.setup):
            conn.execute(stmt)
    else:
        m.setup(conn)
    conn.execute("COMMIT")
    PROGRESS.started = time.monotonic()
    m.batches(conn, log)
    PROGRESS.done, PROGRESS.total, PROGRESS.unit, PROGRESS.detail = 0, 0, "", ""
    PROGRESS.label = {"fingerprints": "Rebuilding the hash index",
                      "review_sort": "Building the Review sort indexes"}.get(m.name, m.label)
    if PROGRESS.active:
        log.warning("%s", PROGRESS.label)
    conn.execute("BEGIN IMMEDIATE")
    for stmt in _split(m.after):
        conn.execute(stmt)
    conn.execute(f"PRAGMA user_version={version}")
    conn.execute("COMMIT")


MIGRATIONS: list[str | Batched] = [
    # v1: milestone 1
    """
    CREATE TABLE roots (
        id          INTEGER PRIMARY KEY,
        path        TEXT NOT NULL UNIQUE,   -- physical path, e.g. /mnt/disk3/Photos
        disk        TEXT NOT NULL,          -- disk or pool name, e.g. disk3, cache
        share       TEXT,                   -- Unraid share name, NULL for custom paths
        user_path   TEXT NOT NULL,          -- what the user knows, e.g. /mnt/user/Photos
        source      TEXT NOT NULL DEFAULT 'share',  -- 'share' or 'custom'
        enabled     INTEGER NOT NULL DEFAULT 1,
        last_scan_job INTEGER,
        last_scan_at  REAL,
        created_at  REAL NOT NULL
    );

    CREATE TABLE files (
        id            INTEGER PRIMARY KEY,
        root_id       INTEGER NOT NULL REFERENCES roots(id) ON DELETE CASCADE,
        dir           TEXT NOT NULL,        -- directory relative to the root, '' for top
        name          TEXT NOT NULL,
        container_id  INTEGER NOT NULL DEFAULT 0,  -- archive file id for members (M3); 0 = on disk
        size          INTEGER NOT NULL,
        mtime_ns      INTEGER NOT NULL,
        dev           INTEGER NOT NULL,
        inode         INTEGER NOT NULL,
        nlink         INTEGER NOT NULL,
        ext           TEXT NOT NULL,        -- lower-case extension without the dot
        state         TEXT NOT NULL DEFAULT 'present',  -- 'present' or 'gone'
        last_seen_run INTEGER NOT NULL,
        error         TEXT,
        UNIQUE (root_id, dir, name, container_id)
    );
    CREATE INDEX files_size ON files(size) WHERE state = 'present';
    CREATE INDEX files_phys ON files(dev, inode);

    CREATE TABLE hashes (
        file_id  INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
        kind     TEXT NOT NULL,            -- partial, blake3, img_exact (later: phash, dhash)
        value    BLOB NOT NULL,
        PRIMARY KEY (file_id, kind)
    ) WITHOUT ROWID;
    CREATE INDEX hashes_kind_value ON hashes(kind, value);

    CREATE TABLE groups (
        id          INTEGER PRIMARY KEY,
        method      TEXT NOT NULL,          -- 'exact', 'image', 'similar'
        key         TEXT NOT NULL,
        size        INTEGER NOT NULL,       -- size of one copy
        file_count  INTEGER NOT NULL,       -- paths in the group
        copies      INTEGER NOT NULL,       -- distinct physical copies (hardlinks count once)
        wasted      INTEGER NOT NULL,       -- size * (copies - 1)
        category    TEXT NOT NULL,
        built_at    REAL NOT NULL,
        UNIQUE (method, key)
    );
    CREATE INDEX groups_wasted ON groups(method, wasted DESC);

    CREATE TABLE group_members (
        group_id  INTEGER NOT NULL REFERENCES groups(id) ON DELETE CASCADE,
        file_id   INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
        role      TEXT NOT NULL DEFAULT 'undecided',  -- keep, remove, undecided
        PRIMARY KEY (group_id, file_id)
    ) WITHOUT ROWID;
    CREATE INDEX group_members_file ON group_members(file_id);

    CREATE TABLE jobs (
        id          INTEGER PRIMARY KEY,
        type        TEXT NOT NULL,          -- scan, benchmark
        params      TEXT NOT NULL DEFAULT '{}',
        state       TEXT NOT NULL DEFAULT 'queued',  -- queued, running, done, failed, stopped (later: interrupted)
        cursor      TEXT NOT NULL DEFAULT '{}',
        progress    TEXT NOT NULL DEFAULT '{}',
        error       TEXT,
        created_at  REAL NOT NULL,
        started_at  REAL,
        finished_at REAL
    );

    CREATE TABLE settings (
        key    TEXT PRIMARY KEY,
        value  TEXT NOT NULL
    );

    CREATE TABLE benchmarks (
        id          INTEGER PRIMARY KEY,
        created_at  REAL NOT NULL,
        result      TEXT NOT NULL
    );
    """,
    # v2: milestone 2, photos and metadata
    """
    CREATE TABLE media (
        file_id      INTEGER PRIMARY KEY REFERENCES files(id) ON DELETE CASCADE,
        mime         TEXT,
        taken_at     TEXT,     -- 'YYYY-MM-DD HH:MM:SS' as recorded by the camera
        camera       TEXT,
        width        INTEGER,
        height       INTEGER,
        duration     REAL,     -- seconds, for video and audio
        gps_lat      REAL,
        gps_lon      REAL,
        orientation  INTEGER,
        extracted_at REAL NOT NULL,
        error        TEXT
    );
    CREATE INDEX media_taken ON media(taken_at);

    -- A file whose content changed loses its metadata, like its hashes.
    CREATE TRIGGER files_changed_media AFTER UPDATE OF size, mtime_ns, inode ON files
    BEGIN
        DELETE FROM media WHERE file_id = NEW.id;
    END;
    """,
    # v3: milestone 3, archives and Google Takeout
    """
    CREATE INDEX files_container ON files(container_id) WHERE container_id != 0;

    CREATE TABLE archives (
        file_id       INTEGER PRIMARY KEY REFERENCES files(id) ON DELETE CASCADE,
        kind          TEXT NOT NULL,      -- zip, tar, 7z
        takeout_set   TEXT,               -- e.g. 'disk3:Backups/takeout-20240301t101010z'; NULL if not a Takeout
        part          INTEGER,
        members       INTEGER NOT NULL DEFAULT 0,
        unpacked      INTEGER NOT NULL DEFAULT 0,   -- total member bytes
        indexed_at    REAL NOT NULL,
        error         TEXT,
        -- coverage, refreshed after every scan
        media_members INTEGER NOT NULL DEFAULT 0,  -- members that are not Takeout JSON
        cov_exact     INTEGER NOT NULL DEFAULT 0,
        cov_image     INTEGER NOT NULL DEFAULT 0,
        cov_archive   INTEGER NOT NULL DEFAULT 0,  -- only in another archive
        cov_new       INTEGER NOT NULL DEFAULT 0,
        new_bytes     INTEGER NOT NULL DEFAULT 0
    );
    CREATE INDEX archives_set ON archives(takeout_set);

    -- Parsed Google Photos JSON sidecars (members or loose files).
    CREATE TABLE sidecar_json (
        file_id      INTEGER PRIMARY KEY REFERENCES files(id) ON DELETE CASCADE,
        title        TEXT,
        taken_at     TEXT,   -- UTC, 'YYYY-MM-DD HH:MM:SS'
        lat          REAL,
        lon          REAL,
        description  TEXT
    );

    -- Which sidecar belongs to which photo; rebuilt after every scan.
    CREATE TABLE sidecars (
        file_id       INTEGER PRIMARY KEY REFERENCES files(id) ON DELETE CASCADE,
        json_file_id  INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE
    );

    -- An archive that changed is indexed again from scratch.
    CREATE TRIGGER files_changed_archive AFTER UPDATE OF size, mtime_ns, inode, dev ON files
    BEGIN
        DELETE FROM files WHERE container_id = NEW.id;
        DELETE FROM archives WHERE file_id = NEW.id;
        DELETE FROM sidecar_json WHERE file_id = NEW.id;
    END;

    -- Members follow their archive: gone when it is gone, back when it is back.
    CREATE TRIGGER files_state_members AFTER UPDATE OF state ON files
    WHEN NEW.container_id = 0 AND NEW.state != OLD.state
    BEGIN
        UPDATE files SET state = NEW.state WHERE container_id = NEW.id;
    END;

    -- Deleting an archive row deletes its members (and theirs, one level down).
    CREATE TRIGGER files_deleted_members AFTER DELETE ON files
    BEGIN
        DELETE FROM files WHERE container_id = OLD.id;
    END;
    """,
    # v4: similar photos (milestone 4)
    """
    CREATE TABLE similar_pairs (
        a      INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
        b      INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
        pdist  INTEGER NOT NULL,          -- pHash Hamming distance
        ddist  INTEGER NOT NULL,          -- dHash Hamming distance
        PRIMARY KEY (a, b)
    ) WITHOUT ROWID;
    CREATE INDEX similar_pairs_b ON similar_pairs(b);

    -- Review decisions, keyed by the two photos' image-data hashes so they
    -- survive rescans, renames and moves.
    CREATE TABLE reviews (
        key_a       BLOB NOT NULL,
        key_b       BLOB NOT NULL,
        decision    TEXT NOT NULL,        -- keep_a, keep_b, both, not_dup, later
        keep        BLOB,                 -- image-data hash of the copy to keep
        decided_at  REAL NOT NULL,
        PRIMARY KEY (key_a, key_b)
    ) WITHOUT ROWID;

    ALTER TABLE groups ADD COLUMN score INTEGER;       -- similar: closest pHash distance
    ALTER TABLE groups ADD COLUMN pending INTEGER;     -- similar: pairs still to review
    ALTER TABLE archives ADD COLUMN cov_similar INTEGER;
    -- Archives indexed before perceptual hashes existed are read once more.
    ALTER TABLE archives ADD COLUMN version INTEGER NOT NULL DEFAULT 1;
    """,
    # v5: reorganisation plans (milestone 5). Preview only: milestone 6 applies them.
    """
    CREATE TABLE plans (
        id          INTEGER PRIMARY KEY,
        name        TEXT NOT NULL,
        kind        TEXT NOT NULL,        -- move
        rule        TEXT NOT NULL,        -- JSON: template, fallback, conflicts
        source      TEXT NOT NULL,        -- JSON: the Browse location and filters
        counts      TEXT NOT NULL,        -- JSON: items per status
        created_at  REAL NOT NULL,
        checked_at  REAL
    );
    CREATE TABLE plan_items (
        plan_id   INTEGER NOT NULL REFERENCES plans(id) ON DELETE CASCADE,
        file_id   INTEGER NOT NULL,       -- no foreign key: a plan outlives a rescan
        src_path  TEXT NOT NULL,
        src_user  TEXT NOT NULL,
        dst_path  TEXT NOT NULL,
        dst_user  TEXT NOT NULL,
        size      INTEGER NOT NULL,
        mtime_ns  INTEGER NOT NULL,
        status    TEXT NOT NULL,
        note      TEXT NOT NULL DEFAULT '',
        stale     INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (plan_id, file_id)
    ) WITHOUT ROWID;
    CREATE INDEX plan_items_status ON plan_items(plan_id, status);
    """,
    # v6: changes to files (milestone 6): marks, actions and their journal
    """
    -- Files you marked for removal, each with the copy that is kept.
    CREATE TABLE marks (
        file_id    INTEGER PRIMARY KEY REFERENCES files(id) ON DELETE CASCADE,
        keep_id    INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
        method     TEXT NOT NULL,         -- exact, image, similar
        marked_at  REAL NOT NULL
    );
    CREATE INDEX marks_keep ON marks(keep_id);

    -- One confirmed change: a batch of removals or the moves of a plan.
    CREATE TABLE actions (
        id          INTEGER PRIMARY KEY,
        kind        TEXT NOT NULL,        -- remove, move
        mode        TEXT NOT NULL,        -- quarantine, delete, hardlink, move
        label       TEXT NOT NULL,
        plan_id     INTEGER,
        state       TEXT NOT NULL DEFAULT 'queued',  -- queued, running, done, stopped, failed, undone
        counts      TEXT NOT NULL DEFAULT '{}',
        job_id      INTEGER,
        created_at  REAL NOT NULL,
        finished_at REAL,
        undone_at   REAL,
        purged_at   REAL
    );

    -- The journal: what was done to each file, so it can be checked and undone.
    CREATE TABLE action_items (
        action_id   INTEGER NOT NULL REFERENCES actions(id) ON DELETE CASCADE,
        seq         INTEGER NOT NULL,
        file_id     INTEGER NOT NULL,
        keep_id     INTEGER,
        method      TEXT,                 -- exact, image, similar (removals)
        src_path    TEXT NOT NULL,        -- where the file was
        src_user    TEXT NOT NULL,
        dst_path    TEXT NOT NULL DEFAULT '',  -- quarantine path, or the plan's destination
        dst_user    TEXT NOT NULL DEFAULT '',
        keep_path   TEXT NOT NULL DEFAULT '',
        quarantine  TEXT NOT NULL DEFAULT '',  -- where the original went (moves across devices, hardlinks)
        size        INTEGER NOT NULL,
        mtime_ns    INTEGER NOT NULL,
        keep_size   INTEGER,
        keep_mtime  INTEGER,
        made_dirs   TEXT NOT NULL DEFAULT '[]',
        status      TEXT NOT NULL DEFAULT 'pending',  -- pending, done, skipped, failed, undone, purged
        note        TEXT NOT NULL DEFAULT '',
        done_at     REAL,
        PRIMARY KEY (action_id, seq)
    ) WITHOUT ROWID;
    CREATE INDEX action_items_status ON action_items(action_id, status);
    """,
    # v7: milestone 6.5, sign-in and audit trail
    """
    CREATE TABLE users (
        id          INTEGER PRIMARY KEY,
        username    TEXT NOT NULL UNIQUE COLLATE NOCASE,
        pw_hash     TEXT NOT NULL,            -- Argon2id, never the password
        created_at  REAL NOT NULL,
        pw_changed_at REAL NOT NULL
    );
    CREATE TABLE sessions (
        token_hash  BLOB PRIMARY KEY,         -- SHA-256 of the cookie value, never the value
        user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        csrf        TEXT NOT NULL,
        created_at  REAL NOT NULL,
        last_seen   REAL NOT NULL,
        auth_at     REAL NOT NULL,            -- last time the password was typed
        ip          TEXT NOT NULL DEFAULT '',
        user_agent  TEXT NOT NULL DEFAULT ''
    ) WITHOUT ROWID;
    CREATE TABLE login_attempts (
        id          INTEGER PRIMARY KEY,
        at          REAL NOT NULL,
        ip          TEXT NOT NULL,
        username    TEXT NOT NULL,
        ok          INTEGER NOT NULL
    );
    CREATE INDEX login_attempts_ip ON login_attempts(ip, at);
    CREATE INDEX login_attempts_at ON login_attempts(at);
    CREATE TABLE lockouts (
        ip          TEXT PRIMARY KEY,
        until       REAL NOT NULL,
        strikes     INTEGER NOT NULL
    ) WITHOUT ROWID;
    CREATE TABLE security_log (
        id          INTEGER PRIMARY KEY,
        at          REAL NOT NULL,
        event       TEXT NOT NULL,            -- signin, signin_failed, locked, signout, change, csrf, ...
        username    TEXT NOT NULL DEFAULT '',
        ip          TEXT NOT NULL DEFAULT '',
        detail      TEXT NOT NULL DEFAULT ''
    );
    CREATE INDEX security_log_at ON security_log(at);
    ALTER TABLE actions ADD COLUMN username TEXT NOT NULL DEFAULT '';
    ALTER TABLE actions ADD COLUMN ip TEXT NOT NULL DEFAULT '';
    """,
    # v8: milestone 7, video and audio (ffprobe headers; stream hashes go in hashes)
    """
    CREATE TABLE av (
        file_id      INTEGER PRIMARY KEY REFERENCES files(id) ON DELETE CASCADE,
        kind         TEXT NOT NULL,       -- audio or video, from the streams
        container    TEXT,                -- ffprobe format name, e.g. 'mov,mp4,m4a,3gp,3g2,mj2'
        duration     REAL,                -- seconds
        bitrate      INTEGER,             -- bits per second, whole file
        vcodec       TEXT,
        width        INTEGER,
        height       INTEGER,
        fps          REAL,
        acodec       TEXT,
        channels     INTEGER,
        sample_rate  INTEGER,
        layout       TEXT NOT NULL DEFAULT '',  -- stream signature: stream-hash candidates share it
        artist       TEXT,
        album        TEXT,
        album_artist TEXT,
        title        TEXT,
        track        INTEGER,
        disc         INTEGER,
        year         TEXT,
        genre        TEXT,
        has_cover    INTEGER NOT NULL DEFAULT 0,
        tags         INTEGER NOT NULL DEFAULT 0,  -- filled tag fields (+1 for cover art): the keeper rule
        probed_at    REAL NOT NULL,
        error        TEXT
    );
    CREATE INDEX av_music ON av(kind, artist, album);
    CREATE INDEX av_layout ON av(layout, duration);

    CREATE TRIGGER files_changed_av AFTER UPDATE OF size, mtime_ns, inode ON files
    BEGIN
        DELETE FROM av WHERE file_id = NEW.id;
    END;
    """,
    # v9: milestone 7.5, the scan log
    """
    CREATE TABLE scan_log (
        id      INTEGER PRIMARY KEY,
        job_id  INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
        at      REAL NOT NULL,
        level   TEXT NOT NULL,            -- info, warn, error
        message TEXT NOT NULL
    );
    CREATE INDEX scan_log_job ON scan_log(job_id, id);
    """,
    # v10: milestone 8, re-encoded songs and videos (fingerprints go in hashes:
    # afp, vfp, and mkey, the key decisions are stored against)
    """
    CREATE TABLE media_pairs (
        a       INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
        b       INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
        kind    TEXT NOT NULL,            -- audio or video
        score   REAL NOT NULL,            -- share of fingerprint bits (audio) or frames (video) that agree
        offset  REAL NOT NULL DEFAULT 0,  -- seconds b is shifted against a
        PRIMARY KEY (a, b)
    ) WITHOUT ROWID;
    CREATE INDEX media_pairs_b ON media_pairs(b);

    CREATE TABLE media_reviews (
        key_a       BLOB NOT NULL,
        key_b       BLOB NOT NULL,
        decision    TEXT NOT NULL,        -- keep_a, keep_b, both, not_dup, later
        keep        BLOB,                 -- key of the copy to keep
        decided_at  REAL NOT NULL,
        PRIMARY KEY (key_a, key_b)
    ) WITHOUT ROWID;
    """,
    # Pages stay quick on a big index: totals per share and disk read this narrow
    # index instead of every row of files, and the error count its own small one.
    """
    CREATE INDEX files_root_state ON files(root_id, state, container_id, size);
    CREATE INDEX files_errors ON files(root_id) WHERE error IS NOT NULL;
    """,
    # Tabs show at once: the heavy totals and checks behind them, as last worked
    # out, so a page (even right after a restart) never waits for them (summaries.py).
    """
    CREATE TABLE summaries (
        key    TEXT PRIMARY KEY,
        sig    TEXT NOT NULL,     -- the data version it belongs to
        at     REAL NOT NULL,     -- when it was worked out
        took   REAL NOT NULL,     -- seconds it took
        value  TEXT NOT NULL      -- JSON
    );
    -- Review's next pairs, closest first, read in order instead of sorting every pair.
    CREATE INDEX similar_pairs_dist ON similar_pairs(pdist, ddist, a, b);
    CREATE INDEX media_pairs_score ON media_pairs(score DESC, a, b);
    """,
    # After a restart a job no longer carries on by itself (restarts.py): it waits
    # as 'interrupted', and a notice says what happened, with Resume and Dismiss.
    """
    CREATE TABLE notices (
        id          INTEGER PRIMARY KEY,
        kind        TEXT NOT NULL,      -- 'restart' (a clean stop) or 'crash' (no clean stop)
        job_id      INTEGER REFERENCES jobs(id) ON DELETE SET NULL,  -- the job it stopped, if any
        resumed     INTEGER NOT NULL DEFAULT 0,  -- 1: the job carried on by itself (the Setup option)
        last_start  REAL,               -- when the deedoop that stopped had started
        created_at  REAL NOT NULL,
        closed_at   REAL                -- Resume or Dismiss pressed
    );
    """,
    # "Mark all for removal" and Review's "Remove both": a mark can have no copy
    # that is kept (keep_id NULL), when you want none of the copies.
    """
    CREATE TABLE marks_new (
        file_id    INTEGER PRIMARY KEY REFERENCES files(id) ON DELETE CASCADE,
        keep_id    INTEGER REFERENCES files(id) ON DELETE CASCADE,  -- NULL: no copy is kept
        method     TEXT NOT NULL,
        marked_at  REAL NOT NULL
    );
    INSERT INTO marks_new(file_id, keep_id, method, marked_at) SELECT file_id, keep_id, method, marked_at FROM marks;
    DROP TABLE marks;
    ALTER TABLE marks_new RENAME TO marks;
    CREATE INDEX marks_keep ON marks(keep_id);
    """,
    # A disk that comes back with another device number (btrfs and ZFS hand them
    # out when they mount) holds the same files: an archive on it is not opened
    # again. Only its size, time or inode (a replaced file) count as a change.
    """
    DROP TRIGGER files_changed_archive;
    CREATE TRIGGER files_changed_archive AFTER UPDATE OF size, mtime_ns, inode ON files
    BEGIN
        DELETE FROM files WHERE container_id = NEW.id;
        DELETE FROM archives WHERE file_id = NEW.id;
        DELETE FROM sidecar_json WHERE file_id = NEW.id;
    END;
    """,
    # Review sorting: each pair carries its sort keys, read in order from an
    # index so the next pair comes at once in any order (review_sort.py).
    # Filled in batches (see _fill_sort_keys).
    Batched("review_sort", "Working out the Review sort keys of each pair", _sort_columns, _fill_sort_keys,
            review_sort.index_sql("similar_pairs", name="similar_pairs") + review_sort.index_sql("media_pairs")),
    # Dropping files that are no longer on disk (prune.py) and a smaller index.
    # The archive triggers looked for members with "container_id = <id>", which
    # cannot use the members-only index files_container: every changed, gone or
    # deleted file read the whole files table (seconds each on a big index on
    # the array). "AND container_id != 0" lets them use it.
    # Song and video fingerprints (4 KB a song) move out of hashes: there they
    # were copied a second time into hashes_kind_value, an index no query ever
    # reads them through, and made up about 80% of a music library's index.
    Batched("fingerprints", "Moving song and video fingerprints to their own table", """
    DROP TRIGGER IF EXISTS files_changed_archive;
    CREATE TRIGGER files_changed_archive AFTER UPDATE OF size, mtime_ns, inode ON files
    BEGIN
        DELETE FROM files WHERE container_id = NEW.id AND container_id != 0;
        DELETE FROM archives WHERE file_id = NEW.id;
        DELETE FROM sidecar_json WHERE file_id = NEW.id;
    END;
    DROP TRIGGER IF EXISTS files_state_members;
    CREATE TRIGGER files_state_members AFTER UPDATE OF state ON files
    WHEN NEW.container_id = 0 AND NEW.state != OLD.state
    BEGIN
        UPDATE files SET state = NEW.state WHERE container_id = NEW.id AND container_id != 0;
    END;
    DROP TRIGGER IF EXISTS files_deleted_members;
    CREATE TRIGGER files_deleted_members AFTER DELETE ON files
    BEGIN
        DELETE FROM files WHERE container_id = OLD.id AND container_id != 0;
    END;
    -- deleting a file looks up the sidecars that point at it
    CREATE INDEX IF NOT EXISTS sidecars_json ON sidecars(json_file_id);

    CREATE TABLE IF NOT EXISTS fingerprints (
        file_id  INTEGER PRIMARY KEY REFERENCES files(id) ON DELETE CASCADE,
        kind     TEXT NOT NULL,           -- afp (song) or vfp (video)
        value    BLOB NOT NULL
    );
    -- a file whose content changed loses its fingerprint, like its hashes
    DROP TRIGGER IF EXISTS files_changed_fingerprint;
    CREATE TRIGGER files_changed_fingerprint AFTER UPDATE OF size, mtime_ns, inode ON files
    BEGIN
        DELETE FROM fingerprints WHERE file_id = NEW.id;
    END;
    -- Rebuilt at the end over what is left: deleting 4 KB entries one by one
    -- from it was most of the time this step took (see _move_fingerprints).
    DROP INDEX IF EXISTS hashes_kind_value;
    """, _move_fingerprints, "CREATE INDEX IF NOT EXISTS hashes_kind_value ON hashes(kind, value);", "files"),
    # Members of an archive that the index could not hold (a path that appears
    # twice, as in an appended tar, or a name SQLite refuses) were left out of
    # its coverage, so an archive could show 100% while a file inside was found
    # nowhere else (issue #65). NULL: indexed before they were counted.
    """
    ALTER TABLE archives ADD COLUMN unstored INTEGER;
    """,
    # A hardlink, a checked copy or an Undo gives a file a new inode or date
    # with the same bytes: its photo details, fingerprint and archive contents
    # stay, instead of being read again on the next scan (issue #71). The
    # change lists such a file in same_content while it updates the row.
    """
    CREATE TABLE IF NOT EXISTS same_content (file_id INTEGER PRIMARY KEY);
    DROP TRIGGER IF EXISTS files_changed_media;
    CREATE TRIGGER files_changed_media AFTER UPDATE OF size, mtime_ns, inode ON files
    WHEN NEW.id NOT IN (SELECT file_id FROM same_content)
    BEGIN
        DELETE FROM media WHERE file_id = NEW.id;
    END;
    DROP TRIGGER IF EXISTS files_changed_av;
    CREATE TRIGGER files_changed_av AFTER UPDATE OF size, mtime_ns, inode ON files
    WHEN NEW.id NOT IN (SELECT file_id FROM same_content)
    BEGIN
        DELETE FROM av WHERE file_id = NEW.id;
    END;
    DROP TRIGGER IF EXISTS files_changed_archive;
    CREATE TRIGGER files_changed_archive AFTER UPDATE OF size, mtime_ns, inode ON files
    WHEN NEW.id NOT IN (SELECT file_id FROM same_content)
    BEGIN
        DELETE FROM files WHERE container_id = NEW.id AND container_id != 0;
        DELETE FROM archives WHERE file_id = NEW.id;
        DELETE FROM sidecar_json WHERE file_id = NEW.id;
    END;
    DROP TRIGGER IF EXISTS files_changed_fingerprint;
    CREATE TRIGGER files_changed_fingerprint AFTER UPDATE OF size, mtime_ns, inode ON files
    WHEN NEW.id NOT IN (SELECT file_id FROM same_content)
    BEGIN
        DELETE FROM fingerprints WHERE file_id = NEW.id;
    END;
    """,
    # A big archive is saved while it is read (archive_index.ArchiveSaver): how
    # many of its files are in the index so far, NULL once it is read in full.
    # A scan that stopped partway carries on from there instead of from zero.
    """
    ALTER TABLE archives ADD COLUMN resume_at INTEGER;
    """,
    # The marked total (Duplicates, Changes) is read from marks alone: with the
    # size of each mark kept here, it never looks up thousands of files spread
    # over the index (a minute on a cold array disk for 20,000 marks).
    """
    ALTER TABLE marks ADD COLUMN size INTEGER NOT NULL DEFAULT 0;
    UPDATE marks SET size = COALESCE((SELECT f.size FROM files f WHERE f.id = marks.file_id), 0);
    """,
    # Pages read what they show from an index in that order: a category's
    # biggest groups (Duplicates), the biggest marked copies (Changes). Both
    # used to sort every group of the method, or every mark, first.
    """
    CREATE INDEX IF NOT EXISTS groups_category ON groups(method, category, wasted DESC);
    CREATE INDEX IF NOT EXISTS marks_size ON marks(size DESC, file_id);
    """,
    # Browse reads a camera's photos in date order (photos without a date
    # last) and an artist's songs from these, instead of every photo or song
    # of the share (minutes on a cold array disk for one page).
    """
    CREATE INDEX IF NOT EXISTS media_camera ON media(camera, taken_at IS NULL, taken_at);
    CREATE INDEX IF NOT EXISTS av_artist ON av(COALESCE(album_artist, artist, ''));
    CREATE INDEX IF NOT EXISTS media_no_gps ON media(file_id) WHERE gps_lat IS NULL;
    """,
    # Browse is gone (0.43, a user: Unraid's file manager lists folders): its
    # artist index and the totals saved for it go too. Organize's filters keep
    # media_camera, media_taken and media_no_gps.
    """
    DROP INDEX IF EXISTS av_artist;
    DELETE FROM summaries WHERE key IN ('facets', 'music');
    """,
    # Frugal with the database (2026-12-08). A scan writes only the files
    # that changed and rebuilds only the groups they touch: scan_dirty holds the
    # duplicate keys (BLAKE3, image data) and the flags ('flag', b'...') of what
    # changed until the scan's groups are rebuilt, so a stopped scan's changes
    # are not forgotten. files_seen finds the files a scan added or changed
    # (last_seen_run is only written for those now) without reading every file.
    # Cost once on a 2M-file index on an array disk: one pass over the files
    # table to build a ~30 MB index, about a minute or two.
    """
    CREATE TABLE IF NOT EXISTS scan_dirty (
        kind   TEXT NOT NULL,     -- blake3, img_exact, or flag
        value  BLOB NOT NULL,
        PRIMARY KEY (kind, value)
    ) WITHOUT ROWID;
    CREATE INDEX IF NOT EXISTS files_seen ON files(last_seen_run);
    CREATE INDEX IF NOT EXISTS files_error ON files(id) WHERE error IS NOT NULL;
    """,
    # A smaller index (2026-12-15: 12.7 GB, 7.3 GB of it similar-photo
    # pairs). Only the pairs Review shows, two loose photos, keep their sort
    # keys; the ~80% with an archive member (kept for the archive coverage)
    # lose them, and the sort indexes hold the shown pairs only. The pairs are
    # copied to a new table in key order and the old one is dropped: the freed
    # pages go back to the disk while nothing runs (compact.py). Cost once on
    # A large index (18M pairs, array disk): read 2.7 GB and write ~1 GB to
    # copy, read the 7.3 GB of the old table and indexes to free them, sort and
    # write ~1 GB of indexes; RAM: the upgrade cache (256 MB) and a 10 MB
    # bitmap; disk: ~2 GB more until the old table is gone. About 1 to 2 hours.
    Batched("lean_pairs", "Making the similar-photo pairs smaller", _lean_pairs_setup, _lean_pairs, ""),
    # A disk that comes back with another device number (btrfs and ZFS hand them
    # out when they mount) holds the same files: their photo details and
    # video/audio headers stay too, not only archive contents and fingerprints.
    """
    DROP TRIGGER IF EXISTS files_changed_media;
    CREATE TRIGGER files_changed_media AFTER UPDATE OF size, mtime_ns, inode ON files
    WHEN NEW.id NOT IN (SELECT file_id FROM same_content)
    BEGIN
        DELETE FROM media WHERE file_id = NEW.id;
    END;
    DROP TRIGGER IF EXISTS files_changed_av;
    CREATE TRIGGER files_changed_av AFTER UPDATE OF size, mtime_ns, inode ON files
    WHEN NEW.id NOT IN (SELECT file_id FROM same_content)
    BEGIN
        DELETE FROM av WHERE file_id = NEW.id;
    END;
    """,
    # Backup sets (backups.py, 2026-12-20): Duplicati volumes are read through
    # their own catalogs instead of a row per block. New, empty tables: instant.
    """
    CREATE TABLE IF NOT EXISTS backup_sets (
        id          INTEGER PRIMARY KEY,
        folder      TEXT NOT NULL,          -- e.g. /mnt/user/Backups/photos (a share folder, on any disk)
        prefix      TEXT NOT NULL,          -- the volumes' name prefix, usually 'duplicati'
        block_hash  TEXT, file_hash TEXT, block_size INTEGER,  -- from the manifests
        sample      BLOB,                   -- up to 4096 smallest block-hash prefixes, 8 bytes each, sorted
        blocks      INTEGER NOT NULL DEFAULT 0,
        block_bytes INTEGER NOT NULL DEFAULT 0,
        volumes     INTEGER NOT NULL DEFAULT 0,
        versions    INTEGER NOT NULL DEFAULT 0,
        read_at     REAL,
        stale       INTEGER NOT NULL DEFAULT 0,  -- lost a volume or a version: read again
        -- hints, saved by the scan when the set or the disk files proved in it changed
        shares      TEXT, files INTEGER, file_bytes INTEGER, twice INTEGER, other_sets INTEGER,
        on_disk     INTEGER, confirmed INTEGER, hints_at REAL,
        UNIQUE (folder, prefix)
    );
    CREATE TABLE IF NOT EXISTS backup_volumes (
        file_id  INTEGER PRIMARY KEY REFERENCES files(id) ON DELETE CASCADE,
        set_id   INTEGER REFERENCES backup_sets(id) ON DELETE CASCADE,
        kind     TEXT NOT NULL,             -- dblock, dindex, dlist, or other (not Duplicati's after all)
        blocks   INTEGER NOT NULL DEFAULT 0,  -- blocks (dblock) or files listed (dlist)
        bytes    INTEGER NOT NULL DEFAULT 0,
        read_at  REAL NOT NULL,
        error    TEXT
    );
    CREATE INDEX IF NOT EXISTS backup_volumes_set ON backup_volumes(set_id);
    CREATE TABLE IF NOT EXISTS backup_files (
        id         INTEGER PRIMARY KEY,
        set_id     INTEGER NOT NULL REFERENCES backup_sets(id) ON DELETE CASCADE,
        path       TEXT NOT NULL,           -- as backed up (the source machine's path)
        sha256     BLOB NOT NULL,           -- of the whole file
        name       TEXT NOT NULL,
        size       INTEGER NOT NULL,
        mtime      INTEGER,                 -- seconds, UTC
        first_seen TEXT NOT NULL,           -- the first version listing it (dlist time)
        UNIQUE (set_id, path, sha256)
    );
    CREATE INDEX IF NOT EXISTS backup_files_hash ON backup_files(sha256);
    CREATE INDEX IF NOT EXISTS backup_files_size ON backup_files(size, set_id);
    DROP TRIGGER IF EXISTS backup_volume_gone;
    CREATE TRIGGER backup_volume_gone AFTER DELETE ON backup_volumes
    WHEN OLD.set_id IS NOT NULL AND OLD.kind IN ('dblock', 'dlist')
    BEGIN
        UPDATE backup_sets SET stale = 1 WHERE id = OLD.set_id;
    END;
    DROP TRIGGER IF EXISTS files_changed_backup;
    CREATE TRIGGER files_changed_backup AFTER UPDATE OF size, mtime_ns, inode ON files
    WHEN NEW.container_id = 0
    BEGIN
        DELETE FROM backup_volumes WHERE file_id = NEW.id;
    END;
    """,
]

# Hash kinds stored in the fingerprints table instead of hashes (see above).
FINGERPRINT_KINDS = ("afp", "vfp")

DEFAULT_SETTINGS: dict[str, Any] = {
    # Shares ticked on the setup screen; their per-disk roots are derived.
    "shares": [],
    # fnmatch patterns, matched against each file or folder name and against
    # its path relative to the share.
    "exclusions": [
        ".Recycle.Bin",
        ".Trash-*",
        "#recycle",
        "@eaDir",
        ".deedoop-quarantine",
    ],
    # Folders holding Google Takeout or other archives. Archives in them are
    # opened and their contents indexed.
    "takeout_paths": [],
    # Also open archives found anywhere else in the selected shares.
    "archives_everywhere": False,
    # Milestone 7: scanners an admin can turn off (see scanners.py). With all
    # of them off, deedoop only compares raw file contents.
    "scanners": {"photo": True, "video": True, "audio": True, "archive": True},
    # Match methods. Exact content is always on; the next three belong to the
    # photo scanner and only run while it is on.
    "image_matching": True,   # same photo, different metadata
    "metadata": True,         # read date taken, camera, size, GPS with ExifTool
    "similar_matching": True,  # similar photos: recompressed or resized copies, reviewed by you
    "similar_threshold": 8,
    # The order of the Review queue, per kind (review_sort.SORTS); kept until changed.
    "review_sort": "close",
    "review_media_sort": "close",
    "similar_media": True,     # re-encoded songs and videos (fingerprints), reviewed by you    # largest pHash distance (0-10) shown as similar
    # Files smaller than this are ignored by the duplicate finder.
    "min_size": 1,
    # 'single': one disk at a time. 'parallel': up to parallel_disks at once.
    "disk_mode": "single",
    "parallel_disks": 2,
    # Sharing the server (see pace.py). 'gentle': idle I/O priority, each disk
    # kept about busy_target_pct busy (gentle_limit 'busy') or capped at
    # read_limit_mbps (gentle_limit 'mbps', and wherever busy time cannot be
    # read), fewer index commits. 'full': as fast as the disks go, at the
    # lowest normal I/O priority.
    "scan_pace": "gentle",
    "gentle_limit": "busy",
    "busy_target_pct": 50,
    # With the busy target: read a disk at a trickle while another program
    # reads it (Jellyfin playing a film), until it is free again (pace.py).
    "step_aside": True,
    "read_limit_mbps": 40,
    # BLAKE3 threads per large file. 1 is right for spinning disks.
    "hash_threads": 1,
    # The last time a benchmark proposal was applied: {"at", "bench_id", "changes":
    # [[label, before, after], ...]}, shown in Setup so it is clear what changed.
    "bench_applied": None,
    # The admin hid the "run the benchmark" suggestion on the dashboard.
    "bench_hint_dismissed": False,
    # Milestone 6: changes to files. Off until you turn them on in Setup.
    "allow_changes": False,
    "allow_direct_delete": False,  # removals skip the quarantine (cannot be undone)
    "quarantine_days": 30,         # quarantined files are deleted after this many days; 0 keeps them
    # Paranoid mode: read both copies again (hash, decode) before a delete, a
    # hardlink or emptying the quarantine. Off: the scan's hash plus unchanged
    # size and date are trusted (2026-12-07).
    "paranoid_checks": False,
    # Milestone 6.5: what people who are not signed in can see. False: a status
    # page and the sign-in form only. True: every page, read-only.
    "public_view": False,
    # Host names the web UI answers to (DNS-rebinding guard). Empty: any.
    "allowed_hosts": [],
    # After a restart (an update, a reboot, a crash) a job that was running waits
    # for Resume on the Dashboard. True: it carries on by itself (restarts.py).
    "resume_after_restart": False,
    # How much a running job writes to its log between its phases' first and
    # last lines (heartbeat.py): 'quiet', 'normal' or 'detailed'.
    "log_detail": "normal",
    # Jobs wait while Unraid runs a parity check, sync, rebuild or disk clear, and
    # carry on when it ends (parity.py). Needs /var/local/emhttp mounted read-only.
    "pause_for_parity": True,
    # Disks whose big files were checked once against the sizes of the files
    # inside archives (engine._with_member_twins, 0.50): later scans look only
    # from new files and new archives. Not a setting anyone changes.
    "member_twins_checked": [],
    "schedule_enabled": False,
    "schedule_start": "01:00",
    "schedule_end": "07:00",
}


# How long a connection waits for another one's write to finish before it gives
# up with "database is locked". The web pages wait a minute at most. A scan's
# own process waits much longer (worker.py sets JOB_BUSY_MS): with the index on
# an array disk, another disk's batch of results or a write-ahead log copy can
# hold the write lock for more than a minute, and a scan that waits a little
# longer is better than one that fails after hours of reading (v0.26.1).
BUSY_MS = 60_000


def set_patience(ms: int) -> None:
    """Connections opened from now on in this process wait ``ms`` for the write lock."""
    global BUSY_MS
    BUSY_MS = int(ms)


class Conn(sqlite3.Connection):
    """A connection to the index that can hand out its sibling connection to
    the small web database (:func:`web`) and closes it with itself."""

    side: sqlite3.Connection | None = None

    def close(self) -> None:
        if self.side is not None:
            self.side.close()
            self.side = None
        super().close()


def connect(path: Path | str, factory: type[sqlite3.Connection] = Conn, paced: bool = True) -> sqlite3.Connection:
    """A connection to the index. ``paced`` (every connection but the web
    pages' own): its reads and writes share the index drive's budget, even in
    the middle of one long statement (indexpace.py, 2026-12-16: every
    heavy task gentle on the server, like scans)."""
    conn = sqlite3.connect(str(path), timeout=BUSY_MS / 1000, isolation_level=None, check_same_thread=False, factory=factory)
    conn.row_factory = sqlite3.Row
    # A new index gives free space back a little at a time (compact.py); set
    # before its first page is written. Only then: on an existing file the
    # pragma can wait for another connection's write lock.
    if not conn.execute("PRAGMA page_count").fetchone()[0]:
        conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute(f"PRAGMA busy_timeout={int(BUSY_MS)}")
    # Keep normal temp B-trees (ORDER BY, temp._since, small CTEs) in memory:
    # on Unraid /tmp is tmpfs (RAM) anyway, and temp_store=FILE routes them
    # through read/write syscalls that indexpace bills at 2x write weight as if
    # they were array-disk parity writes. Large upgrade index builds (_lean_pairs)
    # explicitly switch to temp_store=FILE with temp_store_directory on disk.
    conn.execute("PRAGMA temp_store=MEMORY")
    conn.execute("PRAGMA cache_size=-65536")
    # After a checkpoint the write-ahead log is cut back to this size instead of
    # staying as large as it once grew (it reached gigabytes in a long first scan).
    conn.execute(f"PRAGMA journal_size_limit={WAL_SIZE_LIMIT}")
    conn.execute(f"PRAGMA wal_autocheckpoint={int(AUTOCHECKPOINT_PAGES)}")
    watch(conn, paced=path if paced else None)
    return conn


_connect = connect  # web() opens its side connection with this even where a test replaces connect


# -- what this process's connections are doing ------------------------------------------
#
# A long query and a wait for the write lock both look like silence from the
# outside. SQLite calls a progress handler every few thousand steps of a
# running statement, so a thread whose handler ran a moment ago is in a query;
# Tx records the threads waiting for the write lock. The job's heartbeat
# (heartbeat.py) reads both, through activity(), to say why a step is quiet.

QUERY_STEPS = 50_000   # SQLite steps between two calls of the progress handler
QUERY_GAP = 5.0        # seconds without a call: the thread is no longer in a query
QUERY_PRUNE_SECONDS = 60.0
_activity_lock = threading.Lock()
_queries_pruned = 0.0
_queries: dict[int, list[float]] = {}   # thread -> [busy since, last call] (wall clock)
_waits: dict[int, float] = {}           # thread -> waiting for the write lock since


def _prune_queries_locked(now: float) -> None:
    global _queries_pruned
    if now - _queries_pruned < QUERY_PRUNE_SECONDS and len(_queries) <= 64:
        return
    _queries_pruned = now
    live = {th.ident for th in threading.enumerate() if th.ident is not None}
    for tid in [tid for tid in _queries if tid not in live]:
        del _queries[tid]


def _tick() -> None:
    now, t = time.time(), threading.get_ident()
    with _activity_lock:
        q = _queries.get(t)
        if q is None or now - q[1] > QUERY_GAP:
            _queries[t] = [now, now]
        else:
            q[1] = now
        _prune_queries_locked(now)


def watch(conn: sqlite3.Connection, stop: Callable[[], bool] | None = None,
          paced: Path | str | None | bool = True) -> None:
    """Note the connection's running queries for :func:`activity`; ``stop()``,
    when given, interrupts a statement when it returns True. ``paced``: the
    index path when the connection's I/O is paced (indexpace.charge); True
    keeps what the connection had, None turns it off."""
    if paced is True:
        paced = getattr(conn, "_deedoop_paced", None)
    try:
        conn._deedoop_paced = paced  # type: ignore[attr-defined]
    except AttributeError:
        pass

    def handler() -> int:
        _tick()
        if paced is not None:
            indexpace.charge(paced, stop)
        return 1 if stop is not None and stop() else 0
    steps = min(QUERY_STEPS if stop is None else 10_000, indexpace.STEPS if paced is not None else QUERY_STEPS)
    conn.set_progress_handler(handler, steps)


def activity() -> dict[str, dict[str, float]]:
    """Threads (by ident, as text) in a database query and since when, and
    those waiting for the write lock and since when."""
    now = time.time()
    with _activity_lock:
        live = {th.ident for th in threading.enumerate() if th.ident is not None}
        for tid in [tid for tid in _queries if tid not in live]:
            del _queries[tid]
        queries = {str(t): q[0] for t, q in _queries.items() if now - q[1] <= QUERY_GAP}
        waits = {str(t): since for t, since in _waits.items()}
    return {"queries": queries, "waits": waits, "paced": indexpace.thread_waits(now)}


class _Pooled(Conn):
    """A connection from a :class:`Pool`: ``close()`` hands it back instead."""

    pool: Pool | None = None

    def close(self) -> None:  # the sibling web connection stays with it in the pool
        if self.pool is None or not self.pool._give_back(self):
            super().close()


class Pool:
    """Connections that the web pages keep and reuse, instead of opening one per
    request and part of a page.

    Opening a connection reads the file header, maps the shared WAL index and
    parses the whole schema; a page with its status bar and its sign-in check
    did that three or four times. That costs nothing on an idle SSD, but with
    the index on a spinning array disk that a scan keeps busy, every one of
    those reads waits its turn, and the status bar that each open browser polls
    every second or two took seconds per poll. A kept connection also keeps its
    page cache until another connection commits.

    ``close()`` on a pooled connection gives it back. One still in a
    transaction, or beyond ``size`` idle ones, is really closed, so a page that
    failed half-way never hands its transaction to the next request."""

    CACHE_KIB = 16 * 1024
    """Page cache of each kept connection; the pages ask for little at a time."""

    def __init__(self, path: Path | str, size: int = 8):
        self.path, self.size = path, size
        self._idle: list[_Pooled] = []
        self._lock = threading.Lock()
        self._closed = False

    def get(self) -> sqlite3.Connection:
        with self._lock:
            conn = self._idle.pop() if self._idle else None
        if conn is None:
            conn = connect(self.path, factory=_Pooled, paced=False)  # pages: a little at a time
            conn.execute(f"PRAGMA cache_size=-{self.CACHE_KIB}")
            conn.pool = self
        return conn

    def _give_back(self, conn: _Pooled) -> bool:
        if conn.in_transaction:
            return False
        with self._lock:
            if self._closed or len(self._idle) >= self.size:
                return False
            self._idle.append(conn)
            return True

    def close(self) -> None:
        with self._lock:
            self._closed = True
            idle, self._idle = self._idle, []
        for conn in idle:
            Conn.close(conn)


WAL_SIZE_LIMIT = 64 << 20
# SQLite copies the write-ahead log into the database every this many pages.
# A scan whose index is on an array disk raises it for its own process (see
# pace.py), so the random writes of a checkpoint, each also a parity update,
# come about once a minute instead of every 4 MB.
DEFAULT_AUTOCHECKPOINT_PAGES = 1000
AUTOCHECKPOINT_PAGES = DEFAULT_AUTOCHECKPOINT_PAGES


def shrink_wal(conn: sqlite3.Connection, wait_ms: int = 200, truncate: bool = True) -> bool:
    """Copy the write-ahead log into the database and truncate it, if no reader
    holds it right now. True when it was emptied (``truncate=False``: when
    every page was copied; SQLite then writes the log again from its start,
    without cutting and regrowing the file every minute).

    The copy is made first without blocking anyone (PASSIVE). Only when every
    page is in the database is the log cut back (TRUNCATE), which then has
    nothing left to copy. A TRUNCATE that did the copy itself held the write
    lock for the whole copy: on an array disk, up to 64 MB of random writes,
    each with a parity update, and a scan's writes waiting for it could give
    up with "database is locked" (v0.26.1)."""
    conn.execute(f"PRAGMA busy_timeout={int(wait_ms)}")
    try:
        busy, log, copied = conn.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
        if busy or log < 0 or copied < log:
            return False  # a reader still needs the older pages: next time
        if not truncate:
            return True
        busy, _, _ = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        return busy == 0
    except sqlite3.OperationalError:
        return False
    finally:
        conn.execute(f"PRAGMA busy_timeout={int(BUSY_MS)}")


def write_pairs(conn: sqlite3.Connection, table: str, rows: list[tuple], cols: tuple[str, ...]) -> tuple[int, int]:
    """Make a pair table (similar_pairs, media_pairs) hold exactly ``rows``,
    writing only the difference (frugal rule, 2026-12-08): pairs that are gone
    are deleted, new ones inserted, changed ones updated, the rest left alone.
    ``rows`` start with (a, b); ``cols`` names every column of a row. The
    table is read in its own key order and merged with the sorted rows, so
    neither is held twice. Returns (added, removed). Call inside a transaction."""
    from . import review_sort

    first: dict[tuple, tuple] = {}
    for r in rows:  # a pair found twice keeps its first row, as INSERT OR IGNORE did
        first.setdefault((r[0], r[1]), tuple(r))
    want = sorted(first.values())
    names = ", ".join(cols)
    rest = list(cols[2:])
    adds: list[tuple] = []
    dels: list[tuple] = []
    upds: list[tuple] = []
    i = 0
    for row in conn.execute(f"SELECT {names} FROM {table} ORDER BY a, b"):  # noqa: S608 - SC5: our own names
        have = tuple(row)
        while i < len(want) and tuple(want[i][:2]) < have[:2]:
            adds.append(want[i])
            i += 1
        if i < len(want) and tuple(want[i][:2]) == have[:2]:
            if tuple(want[i]) != have:
                upds.append((*want[i][2:], *want[i][:2]))
            i += 1
        else:
            dels.append(have[:2])
    adds.extend(want[i:])
    conn.executemany(f"DELETE FROM {table} WHERE a = ? AND b = ?", dels)  # noqa: S608 - SC5: our own names
    if upds:
        sets = ", ".join(f"{c} = ?" for c in rest)
        conn.executemany(f"UPDATE {table} SET {sets} WHERE a = ? AND b = ?", upds)  # noqa: S608 - SC5
    conn.executemany(f"INSERT OR IGNORE INTO {table}({names}) VALUES ({', '.join('?' * len(cols))})", adds)  # noqa: S608
    if adds:
        review_sort.fill(conn, table, new_only=True)
    return len(adds), len(dels)


def try_write(conn: sqlite3.Connection, sql: str, params: tuple = (), wait_ms: int = 100) -> bool:
    """Run one small write that can be skipped, waiting at most ``wait_ms`` for
    the write lock (a scan may hold it for a while). False when it was skipped."""
    conn.execute(f"PRAGMA busy_timeout={int(wait_ms)}")
    try:
        conn.execute(sql, params)
        return True
    except sqlite3.OperationalError as e:
        if "locked" not in str(e) and "busy" not in str(e):
            raise
        return False
    finally:
        conn.execute(f"PRAGMA busy_timeout={int(BUSY_MS)}")


def init(path: Path | str, log: logging.Logger | None = None) -> None:
    """Create or upgrade the database. On a big index after an upgrade this can
    take minutes, hours for the biggest steps on an array disk (a large
    write-ahead log to fold in, new indexes to build, rows to move), so ``serve``
    runs it while the web UI already answers with a waiting page that shows
    :data:`PROGRESS`, and each slow step is logged."""
    log = log or logging.getLogger("deedoop.db")
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    wal = Path(str(path) + "-wal")
    try:
        wal_size = wal.stat().st_size
    except OSError:
        wal_size = 0
    conn = connect(path)
    # The upgrade reads and writes much more than a page does: a bigger cache
    # saves reading the same pages from the disk again.
    conn.execute(f"PRAGMA cache_size=-{UPGRADE_CACHE_KIB}")
    try:
        if wal_size > WAL_SIZE_LIMIT:
            _gentle_thread()
            indexpace.wait_for_calm(force=True)
            started = time.monotonic()
            log.warning("Folding the %.1f GB write-ahead log into the database (once); this can take several "
                        "minutes on a slow disk. The web UI shows a waiting page meanwhile.", wal_size / 1e9)
            with heartbeat.ticking(log, "Folding the write-ahead log into the database"):
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            log.warning("Write-ahead log folded in after %.0f s", time.monotonic() - started)
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version and version < len(MIGRATIONS):
            log.warning("Upgrading the database from version %d to %d; on a big index this can take a while.",
                        version, len(MIGRATIONS))
            _gentle_thread()
            PROGRESS.steps = len(MIGRATIONS) - version
        for i, script in enumerate(MIGRATIONS[version:], start=version + 1):
            started = time.monotonic()
            if version:
                PROGRESS.step, PROGRESS.version, PROGRESS.done, PROGRESS.total = i - version, i, 0, 0
                PROGRESS.label = script.label if isinstance(script, Batched) else "Upgrading the database"
                PROGRESS.detail = ""
                PROGRESS.unit = script.unit if isinstance(script, Batched) else ""
                PROGRESS.started = started
                log.warning("Database version %d: %s", i, PROGRESS.label)
            if isinstance(script, Batched):
                _run_batched(conn, path, script, i, log)
            else:
                # one transaction, often one long statement (an index on every file): a line now and then
                with heartbeat.ticking(log, f"Database version {i}") if version else contextlib.nullcontext():
                    conn.execute("BEGIN")
                    for stmt in _split(script):
                        conn.execute(stmt)
                    conn.execute(f"PRAGMA user_version={i}")
                    conn.execute("COMMIT")
            if version and time.monotonic() - started > 5:
                log.warning("Database version %d done in %.0f s", i, time.monotonic() - started)
        if version and version < len(MIGRATIONS):
            shrink_wal(conn, wait_ms=1000)
        _move_to_web(conn, path, log)
        # The same planner statistics on every index, big or small (planner.py).
        from . import planner

        planner.install(conn)
    finally:
        conn.close()
        PROGRESS.reset()


UPGRADE_CACHE_KIB = 256 * 1024


def _gentle_thread() -> None:
    """An upgrade runs at the lowest CPU and disk priority, in its own thread
    (the startup thread, which ends with it), besides the pacing every
    connection has (indexpace.py)."""
    from . import pace

    pace.set_io_priority("gentle")
    try:
        os.setpriority(os.PRIO_PROCESS, 0, 19)  # Linux: this thread only
    except (OSError, AttributeError):
        pass


def _split(script: str) -> list[str]:
    out, buf = [], []
    for line in script.splitlines():
        buf.append(line)
        if sqlite3.complete_statement("\n".join(buf)):
            stmt = "\n".join(buf).strip()
            if stmt:
                out.append(stmt)
            buf = []
    return out


LOCK_SLICE_MS = 30_000  # a long wait for the write lock is made of tries this long, so it shows ...
LOCK_WATCH_MS = 120_000  # ... when the connection may wait longer than this (a job's, see worker.JOB_BUSY_MS)


def _busy_error(e: sqlite3.OperationalError) -> bool:
    return "locked" in str(e) or "busy" in str(e)


def begin_immediate(conn: sqlite3.Connection) -> None:
    """BEGIN IMMEDIATE, waiting as long as the connection's busy timeout for
    the write lock. A long timeout (a job waits up to 15 minutes) is spent in
    slices of LOCK_SLICE_MS, and the wait is noted for :func:`activity`, so
    the job's log can say it is waiting rather than going quiet."""
    total = int(conn.execute("PRAGMA busy_timeout").fetchone()[0])
    if total <= LOCK_WATCH_MS:
        conn.execute("BEGIN IMMEDIATE")
        return
    t, start = threading.get_ident(), time.monotonic()
    try:
        while True:
            left = total - int((time.monotonic() - start) * 1000)
            conn.execute(f"PRAGMA busy_timeout={max(1, min(LOCK_SLICE_MS, left))}")
            try:
                conn.execute("BEGIN IMMEDIATE")
                return
            except sqlite3.OperationalError as e:
                if not _busy_error(e) or (time.monotonic() - start) * 1000 >= total:
                    raise
                with _activity_lock:
                    _waits.setdefault(t, time.time() - (time.monotonic() - start))
    finally:
        with _activity_lock:
            _waits.pop(t, None)
        conn.execute(f"PRAGMA busy_timeout={total}")


class Tx:
    """``with Tx(conn):`` runs the block in one IMMEDIATE transaction."""

    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn

    def __enter__(self) -> sqlite3.Connection:
        begin_immediate(self.conn)
        return self.conn

    def __exit__(self, exc_type, exc, tb) -> None:
        self.conn.execute("ROLLBACK" if exc_type else "COMMIT")


# -- the web database --------------------------------------------------------------
#
# Accounts, sessions, sign-in throttling, the security log and the settings live
# in a small file of their own next to the index (deedoop-web.db). Found on a
# cold array disk (2026-12-07): every form first writes the security log, and
# while a scan's batch held the index's write lock for over a minute the form
# failed with "database is locked". A write to this file never waits for the
# index, and the index's jobs never lock it (they only read the settings).

WEB_TABLES = ("users", "sessions", "login_attempts", "lockouts", "security_log", "settings")
WEB_SCHEMA = """
    CREATE TABLE IF NOT EXISTS users (
        id          INTEGER PRIMARY KEY,
        username    TEXT NOT NULL UNIQUE COLLATE NOCASE,
        pw_hash     TEXT NOT NULL,            -- Argon2id, never the password
        created_at  REAL NOT NULL,
        pw_changed_at REAL NOT NULL
    );
    CREATE TABLE IF NOT EXISTS sessions (
        token_hash  BLOB PRIMARY KEY,         -- SHA-256 of the cookie value, never the value
        user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        csrf        TEXT NOT NULL,
        created_at  REAL NOT NULL,
        last_seen   REAL NOT NULL,
        auth_at     REAL NOT NULL,            -- last time the password was typed
        ip          TEXT NOT NULL DEFAULT '',
        user_agent  TEXT NOT NULL DEFAULT ''
    ) WITHOUT ROWID;
    CREATE TABLE IF NOT EXISTS login_attempts (
        id          INTEGER PRIMARY KEY,
        at          REAL NOT NULL,
        ip          TEXT NOT NULL,
        username    TEXT NOT NULL,
        ok          INTEGER NOT NULL
    );
    CREATE INDEX IF NOT EXISTS login_attempts_ip ON login_attempts(ip, at);
    CREATE INDEX IF NOT EXISTS login_attempts_at ON login_attempts(at);
    CREATE TABLE IF NOT EXISTS lockouts (
        ip          TEXT PRIMARY KEY,
        until       REAL NOT NULL,
        strikes     INTEGER NOT NULL
    ) WITHOUT ROWID;
    CREATE TABLE IF NOT EXISTS security_log (
        id          INTEGER PRIMARY KEY,
        at          REAL NOT NULL,
        event       TEXT NOT NULL,            -- signin, signin_failed, locked, signout, change, csrf, ...
        username    TEXT NOT NULL DEFAULT '',
        ip          TEXT NOT NULL DEFAULT '',
        detail      TEXT NOT NULL DEFAULT ''
    );
    CREATE INDEX IF NOT EXISTS security_log_at ON security_log(at);
    CREATE TABLE IF NOT EXISTS settings (
        key    TEXT PRIMARY KEY,
        value  TEXT NOT NULL
    );
"""
_web_ready: set[str] = set()
_web_lock = threading.Lock()


class WebConn(sqlite3.Connection):
    """A connection to the web database (:func:`web`)."""

    _settings_cache: tuple[int, dict[str, Any]] | None = None


def web_path(index_path: Path | str) -> Path:
    p = Path(index_path)
    return p.with_name(f"{p.stem}-web{p.suffix}")


def _index_path(conn: sqlite3.Connection) -> str:
    return next(r[2] for r in conn.execute("PRAGMA database_list") if r[1] == "main")


def web(conn: sqlite3.Connection) -> sqlite3.Connection:
    """The web database's connection that goes with this index connection
    (opened once, then kept with it, in the pool too). Never in a transaction
    of the index: its writes wait for nobody but other web writes."""
    if isinstance(conn, WebConn):
        return conn
    side = getattr(conn, "side", None)
    if side is not None:
        return side
    path = web_path(_index_path(conn))
    side = _connect(path, factory=WebConn, paced=False)
    side.execute(f"PRAGMA busy_timeout={WEB_BUSY_MS}")
    key = str(path)
    if key not in _web_ready:
        with _web_lock:
            if key not in _web_ready:
                side.executescript(WEB_SCHEMA)
                _web_ready.add(key)
    try:
        conn.side = side  # type: ignore[attr-defined]
    except AttributeError:  # a plain sqlite3 connection (tests): opened again next time
        pass
    return side


def connect_web(index_path: Path | str) -> sqlite3.Connection:
    """Open the web database directly without touching the index."""
    path = web_path(index_path)
    side = connect(path, factory=WebConn)
    side.execute(f"PRAGMA busy_timeout={WEB_BUSY_MS}")
    key = str(path)
    if key not in _web_ready:
        with _web_lock:
            if key not in _web_ready:
                side.executescript(WEB_SCHEMA)
                _web_ready.add(key)
    return side


WEB_BUSY_MS = 30_000  # only other web writes, a few milliseconds each


def _move_to_web(conn: sqlite3.Connection, path: Path | str, log: logging.Logger) -> None:
    """Move the accounts, sessions, throttling, security log and settings out
    of an index made before 0.42 into the web database, once."""
    there = {r[0] for r in conn.execute("SELECT name FROM sqlite_schema WHERE type = 'table'")}
    moving = [t for t in WEB_TABLES if t in there]
    side = web(conn)
    if not moving:
        return
    log.warning("Moving accounts, sessions and settings to %s", web_path(path).name)
    conn.execute("ATTACH DATABASE ? AS w", (str(web_path(path)),))
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            for t in moving:
                cols = ", ".join(f'"{r[1]}"' for r in conn.execute(f"PRAGMA main.table_info({t})"))
                conn.execute(f"INSERT OR IGNORE INTO w.{t}({cols}) SELECT {cols} FROM main.{t}")  # noqa: S608 - fixed names
            for t in ("sessions", *[t for t in moving if t != "sessions"]):  # sessions refer to users
                if t in moving:
                    conn.execute(f"DROP TABLE main.{t}")
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
    finally:
        conn.execute("DETACH DATABASE w")
    if isinstance(side, WebConn):
        side._settings_cache = None
    side.execute("PRAGMA optimize")


# -- settings -----------------------------------------------------------------


def get_settings(conn: sqlite3.Connection) -> dict[str, Any]:
    w = web(conn)
    dv = w.execute("PRAGMA data_version").fetchone()[0]
    cached = getattr(w, "_settings_cache", None)
    if cached is not None and cached[0] == dv:
        return copy.deepcopy(cached[1])
    out = dict(DEFAULT_SETTINGS)
    for row in w.execute("SELECT key, value FROM settings"):
        out[row["key"]] = json.loads(row["value"])
    if isinstance(w, WebConn):
        w._settings_cache = (dv, copy.deepcopy(out))
    return out


def set_settings(conn: sqlite3.Connection, values: dict[str, Any]) -> None:
    conn = web(conn)
    with Tx(conn):
        for k, v in values.items():
            if k not in DEFAULT_SETTINGS:
                raise KeyError(k)
            conn.execute(
                "INSERT INTO settings(key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (k, json.dumps(v)),
            )
    if isinstance(conn, WebConn):
        conn._settings_cache = None


# -- jobs ---------------------------------------------------------------------


def enqueue_job(conn: sqlite3.Connection, type_: str, params: dict | None = None) -> int:
    cur = conn.execute(
        "INSERT INTO jobs(type, params, created_at) VALUES (?, ?, ?)",
        (type_, json.dumps(params or {}), time.time()),
    )
    return int(cur.lastrowid)


LOG_KEEP_JOBS = 30


PROGRESS_KEEP_FIRST = 200   # a job's progress lines kept from its start ...
PROGRESS_KEEP_LAST = 2000   # ... and the latest ones; those in between are dropped


def add_log(conn: sqlite3.Connection, job_id: int, lines: list[tuple[float, str, str]]) -> None:
    if lines:
        with Tx(conn):
            conn.executemany("INSERT INTO scan_log(job_id, at, level, message) VALUES (?, ?, ?, ?)",
                             [(job_id, at, level, msg) for at, level, msg in lines])
            if any(level == "progress" for _, level, _ in lines):
                # A scan of several days on several disks writes thousands of
                # progress lines: its start and its recent past are what matter.
                conn.execute(
                    """DELETE FROM scan_log WHERE job_id = :j AND level = 'progress'
                         AND id > (SELECT id FROM scan_log WHERE job_id = :j AND level = 'progress'
                                   ORDER BY id LIMIT 1 OFFSET :first)
                         AND id < (SELECT id FROM scan_log WHERE job_id = :j AND level = 'progress'
                                   ORDER BY id DESC LIMIT 1 OFFSET :last)""",
                    {"j": job_id, "first": PROGRESS_KEEP_FIRST - 1, "last": PROGRESS_KEEP_LAST - 1})


def prune_logs(conn: sqlite3.Connection, keep: int = LOG_KEEP_JOBS) -> None:
    """Keep the logs of the last ``keep`` jobs."""
    conn.execute("DELETE FROM scan_log WHERE job_id NOT IN (SELECT id FROM jobs ORDER BY id DESC LIMIT ?)", (keep,))


LOG_LEVELS = {"all": ("info", "progress", "warn", "error"), "steps": ("info", "warn", "error"),
              "warn": ("warn", "error")}
LOG_HEAD = 500  # lines shown from a job's start when it logged more than the page shows


def job_log(conn: sqlite3.Connection, job_id: int, warnings_only: bool = False, limit: int = 2000,
            level: str = "") -> list[sqlite3.Row]:
    """A job's log lines, oldest first. ``level``: ``all``, ``steps`` (no
    progress lines) or ``warn`` (warnings and errors only)."""
    return job_log_view(conn, job_id, level or ("warn" if warnings_only else "all"), limit)[0]


def job_log_view(conn: sqlite3.Connection, job_id: int, level: str = "all",
                 limit: int = 2000) -> tuple[list[sqlite3.Row], int]:
    """At most ``limit`` lines: all of them, or the first LOG_HEAD and the
    latest ones, so a running job's newest lines are always on the page.
    Returns the lines and how many in the middle were left out."""
    levels = LOG_LEVELS.get(level, LOG_LEVELS["all"])
    marks = ",".join("?" * len(levels))
    base = f"FROM scan_log WHERE job_id = ? AND level IN ({marks})"  # noqa: S608 - SC5: placeholders only
    total = conn.execute(f"SELECT COUNT(*) {base}", (job_id, *levels)).fetchone()[0]
    if total <= limit:
        return conn.execute(f"SELECT at, level, message {base} ORDER BY id", (job_id, *levels)).fetchall(), 0
    head = conn.execute(f"SELECT at, level, message {base} ORDER BY id LIMIT ?", (job_id, *levels, LOG_HEAD)).fetchall()
    tail = conn.execute(f"SELECT at, level, message {base} ORDER BY id DESC LIMIT ?",
                        (job_id, *levels, limit - LOG_HEAD)).fetchall()
    return head + tail[::-1], total - limit


def active_job(conn: sqlite3.Connection) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM jobs WHERE state IN ('queued', 'running') ORDER BY id LIMIT 1"
    ).fetchone()
