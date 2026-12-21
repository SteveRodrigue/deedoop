"""Scan phases for milestone 3: index archives, pair Takeout sidecars and
compute how much of each archive is already on disk."""

from __future__ import annotations

import os
import sqlite3
import stat
import time
import zipfile
from collections import defaultdict
from collections.abc import Callable

from . import backups, db, dirty, pace
from .archives import (
    ARCHIVE_EXTS,
    JSON_LIMIT,
    Member,
    archive_kind,
    parse_sidecar,
    stream_archive,
    takeout_part,
    zip_signature_of,
)
from .control import Stopped
from .hashing import Expected, FileChanged, _open, full_hash, partial_hash
from .limits import ArchiveTooLarge
from .metadata import METADATA_EXTS, Media
from .names import readable
from .scanner import ext_of

# Version 2 (milestone 4) adds perceptual hashes for photos inside archives;
# archives indexed by an older version are read once more.
ARCHIVE_VERSION = 2
# Archives that a photo inside made fail as a whole before v0.26.1 (the EXIF
# rotation bug, see imaging.upright) are opened again by the next scan.
RETRY_ERROR = "TypeError: bad operand type for abs()%"
# A big archive is saved this often while it is read, so a scan that stops
# partway carries on from there (one short write a minute, as the hashes on an
# index on the array). One read in less time is saved once, at the end.
SAVE_EVERY = pace.ARRAY_FLUSH_SECONDS
# Its error until it is read in full: every page and the removal screen treat it
# as not read (never 100%), and the next scan carries on from resume_at.
PARTWAY = "not read in full yet: the scan stopped partway through it, the next scan carries on from there"


def needed_version(settings: dict) -> int:
    return ARCHIVE_VERSION if settings.get("similar_matching") else 1


def in_scope(paths: list[str], *candidates: str) -> bool:
    for p in paths:
        p = p.rstrip("/")
        if p and any(c == p or c.startswith(p + "/") for c in candidates):
            return True
    return False


def is_takeout_download(name: str) -> bool:
    """A Google Takeout download, found by its name: ``takeout-20240301T101010Z-001.zip``
    (or ``.tgz``), and single-part ones without the ``-001``. These are opened
    wherever they are, so nobody has to know where they saved them."""
    return name.lower().startswith("takeout-") and archive_kind(name) is not None


def in_takeout_folder(*paths: str) -> bool:
    """A file inside an unzipped Takeout: some folder on its path is called ``Takeout``."""
    return any(part.lower() == "takeout" for p in paths for part in p.split("/")[:-1])


# Archives read partway, that failed in a way worth another try, or that an older
# version read without counting left-out members are read again by every scan,
# touched or not (dirty.narrow). A newer reader version (a.version)
# changes the settings signature, so the scan is not narrowed then.
_ARCHIVES_TO_RETRY = (" UNION SELECT file_id FROM archives WHERE resume_at IS NOT NULL OR error IS NOT NULL"
                      " OR (unstored IS NULL AND kind != 'zip')")


def archive_candidates(conn: sqlite3.Connection, settings: dict, disk: str | None = None) -> list[sqlite3.Row]:
    exts = sorted(ARCHIVE_EXTS)
    rows = conn.execute(
        f"""SELECT f.id, f.size, f.dev, f.inode, f.mtime_ns, f.dir, f.name, r.disk, r.path AS root_path,
                   r.user_path, r.id AS root_id,
                   (SELECT COALESCE(a.error, '') FROM archives a WHERE a.file_id = f.id) AS before,
                   (SELECT a.resume_at FROM archives a WHERE a.file_id = f.id) AS resume_at
            FROM files f NOT INDEXED JOIN roots r ON r.id = f.root_id
            WHERE f.state = 'present' AND r.enabled = 1 AND f.container_id = 0
              AND f.ext IN ({",".join("?" * len(exts))}){dirty.narrow(conn, extra=_ARCHIVES_TO_RETRY)}
              AND NOT EXISTS (SELECT 1 FROM archives a WHERE a.file_id = f.id AND a.version >= ?
                              AND (a.error IS NULL OR a.error NOT LIKE ?)
                              -- a tar or 7z indexed before left-out members were counted is
                              -- read once more (issue #65); a zip's list is checked in place
                              AND (a.unstored IS NOT NULL OR a.kind = 'zip')
                              -- read partway when a scan stopped: carry on
                              AND a.resume_at IS NULL)
              {"AND f.root_id IN (SELECT id FROM roots WHERE enabled = 1 AND disk = ?)" if disk is not None else ""}
            ORDER BY r.disk, r.path, f.dir, f.name""",  # SC5: placeholders only
        [*exts, needed_version(settings), RETRY_ERROR,
         *([disk] if disk is not None else [])],
    ).fetchall()
    paths = settings["takeout_paths"]

    def wanted(r) -> bool:
        rel = f"{r['dir']}/{r['name']}" if r["dir"] else r["name"]
        return bool(settings["archives_everywhere"] or is_takeout_download(r["name"]) or in_scope(
            paths, f"{r['user_path']}/{rel}", f"{r['root_path']}/{rel}"))

    out = []
    for r in rows:
        # Duplicati volumes are read through their catalogs (backups.py), below
        if not archive_kind(r["name"]) or backups.volume_kind(r["name"]):
            continue
        if wanted(r):
            out.append(r)
    out += backups.candidates(conn, settings, wanted, disk)
    # Zips read in full before they had a signature: it is taken (a few MB from
    # the end of each), so a later move or copy is recognised without a read.
    # Their size counts 0 in the phase's progress: they take seconds, not hours.
    out += conn.execute(
        f"""SELECT f.id, 0 AS size, f.size AS real_size, f.dev, f.inode, f.mtime_ns, f.dir, f.name, r.disk,
                   r.path AS root_path, r.user_path, r.id AS root_id, NULL AS before, NULL AS resume_at,
                   1 AS sig_only
            FROM archives a CROSS JOIN files f ON f.id = a.file_id JOIN roots r ON r.id = f.root_id
            WHERE f.state = 'present' AND f.container_id = 0 AND r.enabled = 1 AND a.kind = 'zip'
              AND a.error IS NULL AND a.resume_at IS NULL
              AND NOT EXISTS (SELECT 1 FROM hashes h WHERE h.file_id = f.id AND h.kind = 'zip_sig')
              {"AND r.disk = ?" if disk is not None else ""}
            ORDER BY r.path, f.dir, f.name""",  # SC5: placeholders only; CROSS JOIN: from the few archives
        [disk] if disk is not None else []).fetchall()
    return out


def loose_json_candidates(conn: sqlite3.Connection, settings: dict, disk: str | None = None) -> list[sqlite3.Row]:
    """Takeout folders someone already extracted: read their JSON sidecars. They
    are found by the ``Takeout`` folder Google puts at the top of every download,
    and in any folder listed in Setup."""
    paths = settings["takeout_paths"]
    rows = conn.execute(
        f"""SELECT f.id, f.size, f.mtime_ns, f.dir, f.name, r.disk, r.path AS root_path, r.user_path
            FROM files f NOT INDEXED JOIN roots r ON r.id = f.root_id
            WHERE f.state = 'present' AND r.enabled = 1 AND f.container_id = 0 AND f.ext = 'json'
              AND f.size <= {JSON_LIMIT}{dirty.narrow(conn)}
              AND NOT EXISTS (SELECT 1 FROM sidecar_json s WHERE s.file_id = f.id)
              AND NOT EXISTS (SELECT 1 FROM hashes h WHERE h.file_id = f.id AND h.kind = 'json_none')
              {"AND f.root_id IN (SELECT id FROM roots WHERE enabled = 1 AND disk = ?)" if disk is not None else ""}""",  # SC5: placeholders only
        [disk] if disk is not None else [],
    ).fetchall()
    out = []
    for r in rows:
        rel = f"{r['dir']}/{r['name']}" if r["dir"] else r["name"]
        if in_takeout_folder(f"{r['user_path']}/{rel}") or in_scope(
                paths, f"{r['user_path']}/{rel}", f"{r['root_path']}/{rel}"):
            out.append(r)
    return out


def archive_disk(ctx, disk: str, phase: str, rows: list[sqlite3.Row], settings: dict) -> int:
    st, control = ctx.status, ctx.control
    conn = db.connect(ctx.db_path)
    base = 0  # bytes of the archives already read
    work = 0  # archives with new contents in the index (signatures alone add no file)
    reader = backups.Reader(conn, st, SAVE_EVERY)
    try:
        for row in rows:
            control.checkpoint()
            path = os.path.join(row["root_path"], row["dir"], row["name"])
            size = row["size"]
            if _keys(row).get("backup") and _backup_volume(st, reader, row, path, disk, control):
                base += size
                st.disk(disk, done_bytes=base)
                st.add(disk, "done_files", 1)
                continue
            if _keys(row).get("sig_only"):
                # read in full before zips had a signature: take it now (a few MB from
                # its end), so it is recognised if it is moved or copied later
                st.disk(disk, state="signing archives read before", current=path)
                _sign(conn, row, path)
                st.add(disk, "done_files", 1)
                continue
            st.disk(disk, state="opening archives", current=path)

            def at(pos: int, base: int = base, size: int = size) -> None:  # a 50 GB Takeout zip moves too
                st.disk(disk, done_bytes=base + min(max(pos, 0), size))

            with _Claim(ctx, conn, row, path):
                if _same_or_read(ctx, conn, row, path, at, base, disk, settings):
                    work += 1
                    base += size
                    st.disk(disk, done_bytes=base)
                    st.add(disk, "done_files", 1)
                    continue
            base += size
            st.disk(disk, done_bytes=base)
        if reader.volumes:
            _patiently(reader.save, st, "backup sets")
        st.disk(disk, state="done", current="")
    except Stopped:
        if reader.volumes:
            _patiently(reader.save, st, "backup sets")  # keep what was read: the next scan carries on
        raise
    finally:
        conn.close()
    return work


def _backup_volume(st, reader: backups.Reader, row, path: str, disk: str, control) -> bool:
    """Read a Duplicati volume through its table of contents or its catalog
    (backups.py). False when it is not Duplicati's after all: the caller reads
    it as any other archive."""
    st.disk(disk, state="reading backup catalogs", current=path)
    try:
        return reader.read(row, path, control.checkpoint)
    except FileChanged:
        return True  # being written: the next scan sees it
    except Stopped:
        raise
    except sqlite3.OperationalError:
        raise  # the index itself is in trouble: not this volume's fault
    except Exception as e:  # noqa: BLE001 - a damaged volume must not stop the scan
        error = readable(f"{type(e).__name__}: {e}")[:300]
        st.log("warn", f"{path}: {error}")
        reader.failed(row, error)
        return True


def _keys(row) -> dict:
    return {k: row[k] for k in row.keys()} if hasattr(row, "keys") else dict(row)


class _Claim:
    """Two disks reading two copies of one archive at the same time would read
    it twice: the second waits for the first (same size and quick hash), then
    takes its contents. Only between the disks of one scan (threads)."""

    def __init__(self, ctx, conn, row, path):
        self.cond = getattr(ctx, "archive_claims", None)
        self.ctx, self.conn, self.row, self.path, self.key = ctx, conn, row, path, None

    def __enter__(self):
        if self.cond is None or _keys(self.row).get("resume_at"):
            return self
        mine = _stored_hashes(self.conn, self.row["id"])
        if "partial" not in mine:
            try:
                mine["partial"] = partial_hash(self.path, Expected(self.row["size"], self.row["mtime_ns"]))[0]
                _save_hashes(self.conn, self.row["id"], mine)
            except (FileChanged, OSError):
                return self
        self.key = (self.row["size"], mine["partial"])
        claims = self.ctx.archive_claimed
        with self.cond:
            if self.key in claims:
                self.ctx.status.log("info", f"{self.path}: waiting for {claims[self.key]}, which may be the "
                                            "same archive, to be read on another disk")
            while self.key in claims:
                self.cond.wait(1.0)
                self.ctx.control.checkpoint()
            claims[self.key] = self.path
        return self

    def __exit__(self, *exc):
        if self.key is not None:
            with self.cond:
                self.ctx.archive_claimed.pop(self.key, None)
                self.cond.notify_all()
        return False


def _same_or_read(ctx, conn, row, path, at, base, disk, settings) -> bool:
    """Index one archive: from an archive with the same bytes when there is
    one, else by reading it. False when it changed while it was read."""
    st, control = ctx.status, ctx.control
    size = row["size"]
    resume = _keys(row).get("resume_at")
    if resume is None:
        same = None
        try:
            same = find_same(conn, row, settings, control.checkpoint, at, st, disk)
        except FileChanged:
            pass  # it is being written to: read below, the read sees it too
        if same is not None:
            st.disk(disk, state="saving to the index", done_bytes=base + size)
            if same["moved"]:
                n = _patiently(move_archive, st, path, conn, row, same)
                st.log("info", f"{path}: moved here from {same['path']} (same bytes): its {n:,} files "
                               "are kept, not read again")
            else:
                n = copy_twin(conn, row, same, ctx.job_id)
                st.log("info", f"{path}: the same file as {same['path']} (same bytes): "
                               f"its {n:,} files are taken from there instead of being read again")
            return True
        st.disk(disk, state="opening archives")
    if resume:
        st.log("info", f"{path}: carrying on from file {resume + 1:,}, where the last scan stopped")
    elif row["before"] is not None:  # opened before: say why it is read again
        st.log("info", f"{path}: opening it again, " + (
            "the last try failed on the photo EXIF bug fixed in 0.26.1" if row["before"] else
            "it was indexed before photos inside archives were compared"))
    saver = ArchiveSaver(conn, row, ctx.job_id, resume=bool(resume))
    error = None
    found: dict[str, bytes] = {}
    try:
        for m in stream_archive(path, Expected(row["size"], row["mtime_ns"]), control.checkpoint, at,
                                skip=saver.position, found=found, defer=lambda sizes: unique_sizes(conn, sizes, row["id"])):
            saver.add(m)
            if saver.due():
                _patiently(saver.save_partway, st, path)
    except FileChanged:
        return False  # the next scan will see the change (and forget what was saved of it)
    except Stopped:
        # Stopped or out of its time window: keep what was read, the next scan carries on
        if saver.pending:
            st.disk(disk, state="saving to the index")
            _patiently(saver.save_partway, st, path)
        raise
    except ArchiveTooLarge as e:
        error = str(e)
    except (sqlite3.DataError, sqlite3.IntegrityError) as e:
        error = f"could not save its contents ({type(e).__name__}: {e})"[:300]
    except Exception as e:  # noqa: BLE001 - a damaged archive must not stop the scan
        if isinstance(e, sqlite3.OperationalError):
            raise  # the index itself is in trouble: not this archive's fault
        error = readable(f"{type(e).__name__}: {e}")[:300]
    if error:
        st.log("warn", f"{path}: {error}")
    if saver.odd:
        n = len(saver.odd)
        st.log("warn", f"{path}: {n:,} name{'s' if n > 1 else ''} inside "
                       f"{'are' if n > 1 else 'is'} not valid UTF-8, read as Windows-1252 "
                       f"(first: {saver.odd[0]})")
    # Its last byte is read: the progress is at this archive's end while the
    # contents go into the index, so the state says what the time goes on.
    st.disk(disk, state="saving to the index", done_bytes=base + size)
    try:
        skipped = _patiently(saver.finish, st, path, error, found)
        for entry in skipped[:20]:
            st.log("warn", f"{path}: skipped {entry}")
    except (sqlite3.DataError, sqlite3.IntegrityError, ValueError) as e:
        # contents the index cannot hold: note the archive as unreadable, go on with the next
        error = f"could not save its contents ({type(e).__name__}: {e})"[:300]
        st.log("warn", f"{path}: {error}")
        store_archive(conn, row, [], ctx.job_id, error)
    return True


def _sign(conn: sqlite3.Connection, row, path: str) -> None:
    exp = Expected(row["real_size"], row["mtime_ns"])
    have = _stored_hashes(conn, row["id"])
    try:
        if "partial" not in have:
            have["partial"] = partial_hash(path, exp)[0]
        have["zip_sig"] = zip_signature_of(path, exp)
    except zipfile.BadZipFile:
        have["zip_sig"] = b""  # no central directory: never matches, never asked again
    except (FileChanged, OSError):
        return
    _save_hashes(conn, row["id"], have)


# -- the same archive twice, or moved --------------------------------------------
#
# Two archive files with the same bytes (a Takeout downloaded twice, a backup
# of a backup) hold the same files: the second is not opened. Its members are
# copied in the index from the first (archives A, B -> the same contents), so
# every page, count and removal check works on it as on any archive read in full.
#
# An archive moved or renamed outside deedoop is a new path to the walk, and
# its old path is gone. The walk keeps a gone archive's row (prune.drop_gone)
# until the archive phase has run: if a new archive has the same bytes, the
# old one's members move to it (no read, no copy), and what is left is dropped
# when the phase is over (prune.drop_parked).
#
# Same bytes is decided from what is cheapest and certain:
#   same disk, inode, size and date       one file under another name;
#   both BLAKE3 hashes known and equal    (a tar's comes with its read);
#   a zip: same quick hash (first and last 64 KB) and same signature (its
#   central directory: every file's name, size and CRC-32; a few MB from the
#   end of the file);
#   otherwise, both on disk: BLAKE3 of both, which the exact-copy phases
#   would take anyway for two files of one size, so they are saved.

SIG_KINDS = ("partial", "blake3", "zip_sig")


def find_same(conn: sqlite3.Connection, row: sqlite3.Row, settings: dict, checkpoint, at, st, disk) -> dict | None:
    """An archive read in full with the same bytes as ``row`` (``moved`` True
    when it is no longer on disk), or None."""
    peers = conn.execute(
        """SELECT a.file_id, a.unstored, f.state, f.dev, f.inode, f.size, f.mtime_ns, f.dir, f.name,
                  r.disk, r.path AS root_path, r.user_path
           FROM archives a CROSS JOIN files f ON f.id = a.file_id JOIN roots r ON r.id = f.root_id
           WHERE f.size = ? AND f.id != ? AND f.state IN ('present', 'gone') AND f.container_id = 0
             AND r.enabled = 1 AND a.kind = ? AND a.error IS NULL AND a.resume_at IS NULL
             AND a.unstored IS NOT NULL AND a.version >= ?
           ORDER BY f.state = 'present', a.file_id""",  # a moved one first: its members move, nothing is copied
        (row["size"], row["id"], archive_kind(row["name"]), needed_version(settings))).fetchall()
    if not peers:
        return None
    kind = archive_kind(row["name"])
    path = os.path.join(row["root_path"], row["dir"], row["name"])
    exp = Expected(row["size"], row["mtime_ns"])
    mine = _stored_hashes(conn, row["id"])
    for p in peers:
        checkpoint()
        twin = {**dict(p), "path": os.path.join(p["user_path"], p["dir"], p["name"]), "moved": p["state"] == "gone"}
        if (p["disk"], p["inode"], p["mtime_ns"]) == (row["disk"], row["inode"], row["mtime_ns"]):
            return twin  # the same file under another name (or a hardlink)
        theirs = _stored_hashes(conn, p["file_id"])
        here = p["state"] == "present"
        p_path = os.path.join(p["root_path"], p["dir"], p["name"])
        p_exp = Expected(p["size"], p["mtime_ns"])
        try:
            if "blake3" in mine and "blake3" in theirs:
                if mine["blake3"] == theirs["blake3"]:
                    return twin
                continue
            if "partial" not in theirs:
                if not here:
                    continue  # gone, with nothing to compare: it cannot be told apart
                theirs["partial"] = partial_hash(p_path, p_exp)[0]
                _save_hashes(conn, p["file_id"], theirs)
            if "partial" not in mine:
                mine["partial"] = partial_hash(path, exp)[0]
                _save_hashes(conn, row["id"], mine)
            if mine["partial"] != theirs["partial"]:
                continue
            if kind == "zip" and (theirs.get("zip_sig") or here):
                if "zip_sig" not in theirs:
                    theirs["zip_sig"] = zip_signature_of(p_path, p_exp)
                    _save_hashes(conn, p["file_id"], theirs)
                if "zip_sig" not in mine:
                    mine["zip_sig"] = zip_signature_of(path, exp)
                    _save_hashes(conn, row["id"], mine)
                if mine["zip_sig"] and mine["zip_sig"] == theirs["zip_sig"]:
                    return twin
                continue
            if "blake3" not in theirs and not here:
                continue  # gone, and its bytes were never hashed whole
            st.disk(disk, state="checking whether it is a copy of an archive already read")
            threads = max(1, int(settings.get("hash_threads") or 1))
            if "blake3" not in mine:
                read = 0

                def moved(n: int) -> None:
                    nonlocal read
                    read += n
                    at(read)

                mine["blake3"] = full_hash(path, exp, threads, moved, checkpoint)
                _save_hashes(conn, row["id"], mine)
            if "blake3" not in theirs:
                theirs["blake3"] = full_hash(p_path, p_exp, threads, None, checkpoint)
                _save_hashes(conn, p["file_id"], theirs)
        except (FileChanged, OSError, zipfile.BadZipFile):
            continue  # one of them is being written to or cannot be read: the next scan sees it
        if mine["blake3"] == theirs["blake3"]:
            return twin
    return None


def move_archive(conn: sqlite3.Connection, row: sqlite3.Row, old: dict) -> int:
    """Give archive file ``row`` the members of ``old``, the same archive at a
    path it is no longer at: the rows move (no read, no copy), the old file is
    dropped. Returns how many files are inside."""
    ids: list[int] = []
    level = [old["file_id"]]
    while level:  # the members, and the members of the archives inside
        found: list[int] = []
        for i in range(0, len(level), 500):
            chunk = level[i:i + 500]
            found += [r[0] for r in conn.execute(
                f"SELECT id FROM files WHERE container_id != 0 AND container_id IN ({','.join('?' * len(chunk))})",  # noqa: S608
                chunk)]  # SC5: placeholders only; one table, no join
        ids += found
        level = found
    tp = takeout_part(row["name"])
    a = conn.execute("SELECT takeout_set FROM archives WHERE file_id = ?", (old["file_id"],)).fetchone()
    if tp:
        takeout_set = f"{row['root_id']}:{row['dir']}/{tp[0]}"
    elif a and a["takeout_set"]:
        takeout_set = f"{row['root_id']}:{row['dir']}/{row['name']}"  # a single-part Takeout, at its new place
    else:
        takeout_set = None
    with db.Tx(conn):
        conn.execute("UPDATE files SET container_id = ? WHERE container_id = ? AND container_id != 0",
                     (row["id"], old["file_id"]))
        # No trigger fires on these columns: the members keep their hashes, photo details and the rest.
        for i in range(0, len(ids), 500):
            chunk = ids[i:i + 500]
            conn.execute(f"UPDATE files SET root_id = ?, state = 'present' WHERE id IN ({','.join('?' * len(chunk))})",  # noqa: S608
                         [row["root_id"], *chunk])
        conn.execute("DELETE FROM archives WHERE file_id = ?", (row["id"],))
        conn.execute("UPDATE archives SET file_id = ?, takeout_set = ?, part = ?, indexed_at = ? WHERE file_id = ?",
                     (row["id"], takeout_set, tp[1] if tp else None, time.time(), old["file_id"]))
        conn.execute("INSERT OR IGNORE INTO hashes(file_id, kind, value) SELECT ?, kind, value FROM hashes "
                     f"WHERE file_id = ? AND kind IN ({','.join('?' * len(SIG_KINDS))})",  # noqa: S608
                     (row["id"], old["file_id"], *SIG_KINDS))
        conn.execute("DELETE FROM files WHERE id = ?", (old["file_id"],))
    return len(ids)


def _stored_hashes(conn: sqlite3.Connection, file_id: int) -> dict[str, bytes]:
    return {r[0]: r[1] for r in conn.execute(
        "SELECT kind, value FROM hashes WHERE file_id = ? AND kind IN ('partial', 'blake3', 'zip_sig')", (file_id,))}


def _save_hashes(conn: sqlite3.Connection, file_id: int, values: dict[str, bytes]) -> None:
    with db.Tx(conn):
        conn.executemany("INSERT OR REPLACE INTO hashes(file_id, kind, value) VALUES (?, ?, ?)",
                         [(file_id, k, v) for k, v in values.items()])


def unique_sizes(conn: sqlite3.Connection, sizes: set[int], archive_id: int) -> set[int]:
    """The ``sizes`` no file in the index has (a zip's members of those sizes
    are listed, not read: archives.may_defer). Counted from the size index
    alone, 500 sizes a query. The archive's own members from an older read
    (a re-read) are not counted, so a re-read lists what the first read did."""
    todo = sorted(sizes)
    held: dict[int, int] = {}
    for i in range(0, len(todo), 500):
        chunk = todo[i:i + 500]
        held.update(conn.execute(
            f"SELECT size, COUNT(*) FROM files WHERE state = 'present' AND size IN ({','.join('?' * len(chunk))}) "  # noqa: S608
            "GROUP BY size", chunk).fetchall())  # SC5: placeholders only
    if held:
        # its own older rows, through the members-only index (one archive's members)
        for size, n in conn.execute("SELECT size, COUNT(*) FROM files WHERE container_id = ? AND container_id != 0 "
                                    "AND state = 'present' GROUP BY size", (archive_id,)):
            if size in held:
                held[size] -= n
    return {s for s in sizes if held.get(s, 0) <= 0}


def members_from_index(conn: sqlite3.Connection, top: int) -> list[Member]:
    """The members of archive ``top`` as the index holds them (with the members
    of the archives inside it), in the order they were read."""
    by_id: dict[int, Member] = {}
    tops: list[Member] = []
    level = [top]
    while level:
        found: list[tuple[int, int]] = []
        for i in range(0, len(level), 500):
            chunk = level[i:i + 500]
            for r in conn.execute(
                    f"""SELECT id, container_id, dir, name, size, mtime_ns, error FROM files
                        WHERE container_id != 0 AND container_id IN ({",".join("?" * len(chunk))})""",  # noqa: S608
                    chunk):  # SC5: placeholders only; no join, so the id list plans as it should
                m = Member(f"{r['dir']}/{r['name']}" if r["dir"] else r["name"], r["size"], r["mtime_ns"],
                           error=r["error"])
                by_id[r["id"]] = m
                found.append((r["id"], r["container_id"]))
        found.sort()  # rowid order is the order they were saved in
        for fid, parent in found:
            (tops if parent == top else by_id[parent].children).append(by_id[fid])
        level = [fid for fid, _ in found]
    ids = list(by_id)
    cols = "mime, taken_at, camera, width, height, duration, gps_lat, gps_lon, orientation, error"
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        marks = ",".join("?" * len(chunk))
        for r in conn.execute(f"SELECT file_id, kind, value FROM hashes WHERE file_id IN ({marks})", chunk):  # noqa: S608
            by_id[r[0]].hashes[r[1]] = r[2]
        for r in conn.execute(f"SELECT file_id, {cols} FROM media WHERE file_id IN ({marks})", chunk):  # noqa: S608
            by_id[r[0]].media = Media(*tuple(r)[1:])
        for r in conn.execute(  # noqa: S608 - SC5: fixed columns, placeholders
                f"SELECT file_id, title, taken_at, lat, lon, description FROM sidecar_json WHERE file_id IN ({marks})",
                chunk):
            by_id[r[0]].sidecar = {"title": r[1], "taken_at": r[2], "lat": r[3], "lon": r[4], "description": r[5]}
    return tops


def copy_twin(conn: sqlite3.Connection, row: sqlite3.Row, twin: dict, run_id: int) -> int:
    """Index ``row`` with the members of ``twin``; returns how many files."""
    members = members_from_index(conn, twin["file_id"])
    saver = ArchiveSaver(conn, row, run_id)
    saver.unstored = twin["unstored"] or 0  # what the index could not hold there, it cannot here
    for m in members:
        saver.add(m)
    _patiently(saver.finish, None, "", None)
    return saver.members


def json_disk(ctx, disk: str, phase: str, rows: list[sqlite3.Row], settings: dict) -> None:
    conn = db.connect(ctx.db_path)
    try:
        for row in rows:
            ctx.control.checkpoint()
            path = os.path.join(row["root_path"], row["dir"], row["name"])
            try:
                fd = _open(path)
                with os.fdopen(fd, "rb") as f:
                    data = f.read(JSON_LIMIT + 1)
            except OSError:
                continue
            side = parse_sidecar(data)
            with db.Tx(conn):
                if side:
                    conn.execute(
                        "INSERT OR REPLACE INTO sidecar_json(file_id, title, taken_at, lat, lon, description) "
                        "VALUES (?, ?, ?, ?, ?, ?)",
                        (row["id"], side["title"], side["taken_at"], side["lat"], side["lon"], side["description"]),
                    )
                else:  # not a Google Photos sidecar: remember, so it is not read again
                    conn.execute("INSERT OR REPLACE INTO hashes(file_id, kind, value) VALUES (?, 'json_none', x'')",
                                 (row["id"],))
            ctx.status.add(disk, "done_files", 1)
    finally:
        conn.close()


# A fully read archive (hours for a big Takeout zip) is not lost to a busy index:
# saving it waits the connection's whole busy timeout this many more times.
STORE_TRIES = 4


# Members are found through the partial index files_container (container_id != 0).
# SQLite only uses it when the query itself says "container_id != 0": with
# "container_id = ?" alone it reads the whole files table (db.py fixed the same
# thing in the archive triggers).
DROP_MEMBERS = "DELETE FROM files WHERE container_id = ? AND container_id != 0"
# The files inside archive :top, and inside the archives it holds, that are not
# archives themselves (their own members are counted instead). Alias ``m``.
LEAF_MEMBERS_OF_TOP = """m.container_id != 0
      AND m.container_id IN (SELECT :top UNION ALL
                             SELECT id FROM files WHERE container_id = :top AND container_id != 0)
      AND NOT EXISTS (SELECT 1 FROM files c WHERE c.container_id = m.id AND c.container_id != 0)"""


def _patiently(save, st, path, *args):
    for attempt in range(1, STORE_TRIES + 1):
        try:
            return save(*args)
        except sqlite3.OperationalError as e:
            if attempt == STORE_TRIES or not ("locked" in str(e) or "busy" in str(e)):
                raise
            if st is not None:
                st.log("warn", f"{path}: the index is busy, saving what was read again ({attempt + 1} of {STORE_TRIES})")
    raise AssertionError("unreachable")  # pragma: no cover


class ArchiveSaver:
    """Saves one archive's members as they are read. A read that takes longer
    than SAVE_EVERY is saved partway (archives.resume_at = how many top-level
    members are in the index, error = PARTWAY), so the next scan carries on
    from there; finish() writes the rest and marks the archive read in full."""

    def __init__(self, conn: sqlite3.Connection, row: sqlite3.Row, run_id: int, resume: bool = False):
        self.conn, self.row, self.run_id = conn, row, run_id
        self.kind = archive_kind(row["name"])
        self.tp = takeout_part(row["name"])
        self.takeout_set = f"{row['root_id']}:{row['dir']}/{self.tp[0]}" if self.tp else None
        self.position = self.members = self.unpacked = self.unstored = 0
        self.started = False  # members of this read (or of the one it carries on) are in the index
        if resume:
            a = conn.execute("SELECT resume_at, members, unpacked, unstored, takeout_set FROM archives "
                             "WHERE file_id = ? AND resume_at IS NOT NULL", (row["id"],)).fetchone()
            if a is not None:
                self.position, self.members, self.unpacked = a["resume_at"], a["members"], a["unpacked"]
                self.unstored, self.takeout_set = a["unstored"] or 0, a["takeout_set"] or self.takeout_set
                self.started = True
        self.first: list[str] = []  # the first paths seen: is it a single-part Takeout?
        self.pending: list[Member] = []
        self.odd: list[str] = []
        self.skipped: list[str] = []
        self.last = time.monotonic()

    def add(self, m: Member) -> None:
        self.pending.append(m)
        if len(self.first) < 50:
            self.first.append(m.path)
        self.odd.extend(x.path for x in m.walk() if x.odd_name)

    def due(self) -> bool:
        return time.monotonic() - self.last >= SAVE_EVERY

    def save_partway(self) -> None:
        self._write(PARTWAY, partway=True)

    def finish(self, error: str | None, own: dict[str, bytes] | None = None) -> list[str]:
        """``own``: the archive file's own hashes that came with the read (a
        tar's BLAKE3, a zip's signature), saved with it so a later copy or
        move of it is known without reading it."""
        if error:
            # a read that failed keeps nothing of what it read, as before
            self.pending, self.started = [], False
            self.members = self.unpacked = self.unstored = 0
        self._write(error, partway=False, own=None if error else own)
        return self.skipped

    def _write(self, error: str | None, partway: bool, own: dict[str, bytes] | None = None) -> None:
        conn, row = self.conn, self.row
        if self.takeout_set is None and any(p.startswith("Takeout/") for p in self.first):
            self.takeout_set = f"{row['root_id']}:{row['dir']}/{row['name']}"  # a single-part Takeout
        skipped: list[str] = []
        with db.Tx(conn):
            if not self.started:
                # Another read's members (an older version, a failed try). "AND container_id
                # != 0" lets SQLite use the members-only index: without it this read the whole
                # files table once per archive (12 min on a 2.6M-file index on the array).
                conn.execute(DROP_MEMBERS, (row["id"],))
            _insert_members(conn, row, row["id"], self.pending, self.run_id, skipped)
            members = self.members + _count(self.pending)
            unpacked = self.unpacked + sum(m.size for m in self.pending)
            unstored = self.unstored + len(skipped)
            conn.execute(
                "INSERT OR REPLACE INTO archives(file_id, kind, takeout_set, part, members, unpacked, indexed_at, "
                "error, version, unstored, resume_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (row["id"], self.kind, self.takeout_set, self.tp[1] if self.tp else None, members, unpacked,
                 time.time(), error, ARCHIVE_VERSION, unstored,
                 self.position + len(self.pending) if partway else None),
            )
            if own:
                conn.executemany("INSERT OR REPLACE INTO hashes(file_id, kind, value) VALUES (?, ?, ?)",
                                 [(row["id"], k, v) for k, v in own.items()])
        # written: only now, so a retry after a busy index writes the same again
        self.started = True
        self.position += len(self.pending)
        self.members, self.unpacked, self.unstored = members, unpacked, unstored
        self.skipped.extend(skipped)
        self.pending = []
        self.last = time.monotonic()


def store_archive(conn: sqlite3.Connection, row: sqlite3.Row, members: list[Member], run_id: int,
                  error: str | None) -> list[str]:
    """Save one archive and its members at once. Returns the members that could
    not be saved: they are left out, the rest of the archive is kept."""
    saver = ArchiveSaver(conn, row, run_id)
    for m in members:
        saver.add(m)
    return saver.finish(error)


def _count(members: list[Member]) -> int:
    return sum(1 + len(m.children) for m in members)


def _insert_members(conn, row, container_id: int, members: list[Member], run_id: int, skipped: list[str]) -> None:
    for m in members:
        # One member that cannot be stored (text SQLite refuses) is left out on its
        # own: the savepoint undoes its half-written rows, the archive goes on.
        conn.execute("SAVEPOINT member")
        try:
            _insert_member(conn, row, container_id, m, run_id, skipped)
        except UnicodeEncodeError:
            conn.execute("ROLLBACK TO member")
            skipped.append(f"{readable(m.path)}: it cannot be saved in the index")
        conn.execute("RELEASE member")


def _insert_member(conn, row, container_id: int, m: Member, run_id: int, skipped: list[str]) -> None:
    cur = conn.execute(
        "INSERT OR IGNORE INTO files(root_id, dir, name, container_id, size, mtime_ns, dev, inode, nlink, ext, "
        "last_seen_run, error) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?)",
        (row["root_id"], m.dir, m.name, container_id, m.size, m.mtime_ns, row["dev"], row["inode"],
         ext_of(m.name), run_id, m.error),
    )
    if not cur.rowcount:
        # The same path twice in one archive (an appended tar holds each newer
        # version after the older one). Only one row fits, so the other copy is
        # counted as left out: the archive never reaches 100% (issue #65).
        skipped.append(f"{readable(m.path)}: the same path appears more than once inside, so only the first "
                       "is compared")
        return
    fid = cur.lastrowid
    if m.hashes and not m.error:
        conn.executemany("INSERT INTO hashes(file_id, kind, value) VALUES (?, ?, ?)",
                         [(fid, k, v) for k, v in m.hashes.items()])
    if m.media is not None:
        md = m.media
        conn.execute(
            "INSERT INTO media(file_id, mime, taken_at, camera, width, height, duration, gps_lat, gps_lon, "
            "orientation, extracted_at, error) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (fid, md.mime, md.taken_at, md.camera, md.width, md.height, md.duration, md.gps_lat, md.gps_lon,
             md.orientation, time.time(), md.error),
        )
    if m.sidecar:
        sd = m.sidecar
        conn.execute(
            "INSERT INTO sidecar_json(file_id, title, taken_at, lat, lon, description) VALUES (?,?,?,?,?,?)",
            (fid, sd["title"], sd["taken_at"], sd["lat"], sd["lon"], sd["description"]),
        )
    if m.children:
        _insert_members(conn, row, fid, m.children, run_id, skipped)


# -- sidecar pairing ---------------------------------------------------------------


def pair_sidecars(conn: sqlite3.Connection) -> int:
    """Match every parsed sidecar with its photo in the same folder.

    Members of a multi-part Takeout are matched across all its parts, because
    Google often puts a photo and its JSON in different zips.
    """
    from .archives import match_sidecars

    def scope_of(r) -> tuple:
        if r["container_id"] == 0:
            return ("loose", r["root_share"] or r["root_id"], r["dir"])
        return ("arch", r["takeout_set"] or r["top_id"], r["dir"])

    media_exts = METADATA_EXTS
    rows = conn.execute(
        """
        WITH scoped AS (
            SELECT f.id, f.dir, f.name, f.ext, f.container_id, f.root_id, r.share AS root_share,
                   COALESCE(a.file_id, a2.file_id) AS top_id, COALESCE(a.takeout_set, a2.takeout_set) AS takeout_set
            FROM files f JOIN roots r ON r.id = f.root_id
            LEFT JOIN archives a ON a.file_id = f.container_id
            LEFT JOIN files p ON p.id = f.container_id
            LEFT JOIN archives a2 ON a2.file_id = p.container_id
            WHERE f.state = 'present' AND r.enabled = 1
        )
        SELECT s.*, sj.title, sj.file_id IS NOT NULL AS is_json FROM scoped s
        LEFT JOIN sidecar_json sj ON sj.file_id = s.id
        WHERE sj.file_id IS NOT NULL
           OR (s.dir || '/') IN (SELECT DISTINCT f2.dir || '/' FROM sidecar_json j JOIN files f2 ON f2.id = j.file_id)
        """
    ).fetchall()
    names: dict[tuple, dict[str, int]] = defaultdict(dict)
    jsons: dict[tuple, dict[str, tuple[int, dict]]] = defaultdict(dict)
    for r in rows:
        key = scope_of(r)
        if r["is_json"]:
            jsons[key][r["name"]] = (r["id"], {"title": r["title"]})
        elif r["ext"] in media_exts:
            names[key].setdefault(r["name"], r["id"])
    pairs: dict[int, int] = {}
    for key, js in jsons.items():
        if names.get(key):
            pairs.update(match_sidecars(names[key], js))
    with db.Tx(conn):
        conn.execute("DELETE FROM sidecars")
        conn.executemany("INSERT INTO sidecars(file_id, json_file_id) VALUES (?, ?)", list(pairs.items()))
    return len(pairs)


# -- coverage --------------------------------------------------------------------

_LOOSE_HAS = """EXISTS (SELECT 1 FROM hashes h2 JOIN files f2 ON f2.id = h2.file_id JOIN roots r2 ON r2.id = f2.root_id
                        WHERE h2.kind = '{kind}' AND h2.value = {val} AND f2.container_id = 0
                          AND f2.state = 'present' AND r2.enabled = 1)"""
_OTHER_ARCHIVE_HAS = """EXISTS (SELECT 1 FROM hashes h3 JOIN files f3 ON f3.id = h3.file_id
                        WHERE h3.kind = 'blake3' AND h3.value = hb.value AND f3.container_id != 0
                          AND f3.state = 'present' AND f3.id != m.id AND COALESCE(
                            (SELECT p.container_id FROM files p WHERE p.id = f3.container_id AND p.container_id != 0),
                            f3.container_id) != {top})"""

# A loose photo that looks the same (within the similar threshold) and that
# nobody marked as a different photo.
_LOOSE_SIMILAR = """EXISTS (SELECT 1 FROM similar_pairs sp JOIN files f4 ON f4.id = (CASE WHEN sp.a = m.id THEN sp.b ELSE sp.a END)
                    JOIN roots r4 ON r4.id = f4.root_id
                    WHERE (sp.a = m.id OR sp.b = m.id) AND sp.pdist <= {threshold}
                      AND f4.container_id = 0 AND f4.state = 'present' AND r4.enabled = 1
                      AND NOT EXISTS (SELECT 1 FROM reviews rv JOIN hashes x ON x.file_id = m.id AND x.kind = 'img_exact'
                                      JOIN hashes y ON y.file_id = f4.id AND y.kind = 'img_exact'
                                      WHERE rv.decision = 'not_dup'
                                        AND rv.key_a = MIN(x.value, y.value) AND rv.key_b = MAX(x.value, y.value)))"""

# A member with no BLAKE3 and no error was listed, not read: no other file has
# its size, so it is new (archives.may_defer).
MEMBER_STATUS = f"""
    CASE
      WHEN m.error IS NOT NULL THEN 'unreadable'
      WHEN hb.value IS NULL THEN 'new'
      WHEN {_LOOSE_HAS.format(kind='blake3', val='hb.value')} THEN 'exact'
      WHEN hi.value IS NOT NULL AND {_LOOSE_HAS.format(kind='img_exact', val='hi.value')} THEN 'image'
      WHEN hi.value IS NOT NULL AND {{similar}} THEN 'similar'
      WHEN {_OTHER_ARCHIVE_HAS} THEN 'archive'
      ELSE 'new'
    END
"""


def member_status_sql(top_expr: str, threshold: int | None = None) -> str:
    """SQL for a member's status. ``threshold`` None leaves similar photos out."""
    similar = "0" if threshold is None else _LOOSE_SIMILAR.replace("{threshold}", str(int(threshold)))
    return MEMBER_STATUS.replace("{similar}", similar).replace("{top}", top_expr)


def refresh_coverage(conn: sqlite3.Connection, threshold: int | None = None,
                     only: set[int] | None = None, progress: Callable[..., None] | None = None) -> None:
    """For every archive (or those in ``only``): how many members are already on
    disk (exact or same photo), only in another archive, or new. Takeout JSON
    sidecars and folders' metadata.json are counted apart.

    Every count is worked out first and only the results are written, in one
    short transaction: the reads (several lookups per member, every member of
    every archive) used to run inside it and held the write lock all along,
    so pages waiting to write gave up with "database is locked" (issue #77)."""
    archives = {r[0]: (r[1] or 0, r[2] is not None)
                for r in conn.execute("SELECT file_id, unstored, takeout_set FROM archives")
                if only is None or r[0] in only}
    status_sql = member_status_sql(":top", threshold)
    rows: list[tuple] = []
    for n, (aid, (unstored, takeout)) in enumerate(archives.items()):
        if progress is not None:
            progress(done=n, todo=len(archives), unit="archives")
        counts: dict[str, int] = defaultdict(int)
        new_bytes = 0
        for r in conn.execute(
            f"""SELECT m.size, m.ext, sj.file_id IS NOT NULL AS is_sidecar, {status_sql} AS status
                FROM files m
                LEFT JOIN hashes hb ON hb.file_id = m.id AND hb.kind = 'blake3'
                LEFT JOIN hashes hi ON hi.file_id = m.id AND hi.kind = 'img_exact'
                LEFT JOIN sidecar_json sj ON sj.file_id = m.id
                WHERE {LEAF_MEMBERS_OF_TOP}""",
            {"top": aid},
        ):
            if not_counted(r, takeout):
                continue
            counts[r["status"]] += 1
            if r["status"] == "new":
                new_bytes += r["size"]
        # members the index could not hold count as new: never compared (issue #65)
        rows.append((sum(counts.values()) + unstored, counts["exact"], counts["image"], counts["similar"],
                     counts["archive"], counts["new"] + counts["unreadable"] + unstored, new_bytes, aid))
    with db.Tx(conn):
        conn.executemany(
            "UPDATE archives SET media_members = ?, cov_exact = ?, cov_image = ?, cov_similar = ?, cov_archive = ?, "
            "cov_new = ?, new_bytes = ? WHERE file_id = ?", rows)


SMALL_JSON = 64 * 1024


def not_counted(member: sqlite3.Row, takeout: bool) -> bool:
    """A Google Photos sidecar, or in a Takeout any small JSON file (Google adds
    them everywhere). In any other archive a JSON file is a file like the rest:
    a project's settings.json may be the one thing it holds (issue #67)."""
    return bool(member["is_sidecar"]) or (takeout and member["ext"] == "json" and member["size"] < SMALL_JSON)


def archives_sharing(conn: sqlite3.Connection, file_ids: set[int],
                     progress: Callable[..., None] | None = None) -> set[int]:
    """Top-level archives with a member whose content (byte for byte, or the
    same photo) one of ``file_ids`` has: their coverage may have changed when
    those files changed (issue #76).

    CROSS JOIN keeps SQLite on the given files first. With a plain JOIN and a
    long IN list, the planner (no ANALYZE) walked every hash of the index and
    probed the list for each: about a billion lookups for 500 files, hours
    after a change on a 2M-file index on an array disk."""
    out: set[int] = set()
    ids = list(file_ids)
    parts = (len(ids) + 499) // 500
    for i in range(0, len(ids), 500):
        if progress is not None:
            progress(done=i // 500, todo=parts, unit="parts")
        chunk = ids[i:i + 500]
        marks = ",".join("?" * len(chunk))
        for r in conn.execute(
            f"""SELECT DISTINCT COALESCE((SELECT p.container_id FROM files p WHERE p.id = m.container_id
                                          AND p.container_id != 0), m.container_id)
                FROM hashes h CROSS JOIN hashes hm ON hm.kind = h.kind AND hm.value = h.value
                CROSS JOIN files m ON m.id = hm.file_id
                WHERE h.file_id IN ({marks}) AND h.kind IN ('blake3', 'img_exact') AND m.container_id != 0""",  # noqa: S608
                chunk):
            out.add(r[0])
        # members that only look like one of the files (similar photos)
        for x, y in (("a", "b"), ("b", "a")):
            for r in conn.execute(
                f"""SELECT DISTINCT COALESCE((SELECT p.container_id FROM files p WHERE p.id = m.container_id
                                              AND p.container_id != 0), m.container_id)
                    FROM similar_pairs sp CROSS JOIN files m ON m.id = sp.{y}
                    WHERE sp.{x} IN ({marks}) AND m.container_id != 0""",  # noqa: S608 - SC5: fixed names, placeholders
                    chunk):
                out.add(r[0])
    return out


def archives_with_keys(conn: sqlite3.Connection, keys: dict[str, set[bytes]]) -> set[int]:
    """Top-level archives with a member whose BLAKE3 or image data is one of
    ``keys`` (dirty.py): the ones whose coverage a scan's changes can move.
    Through the hash index, a lookup per key, never every member."""
    out: set[int] = set()
    for kind, values in keys.items():
        vals = list(values)
        for i in range(0, len(vals), 500):
            chunk = vals[i:i + 500]
            for r in conn.execute(
                f"""SELECT DISTINCT COALESCE((SELECT p.container_id FROM files p WHERE p.id = m.container_id
                                              AND p.container_id != 0), m.container_id)
                    FROM hashes hm CROSS JOIN files m ON m.id = hm.file_id
                    WHERE hm.kind = ? AND hm.value IN ({",".join("?" * len(chunk))}) AND m.container_id != 0""",  # noqa: S608 - SC5: placeholders only
                    [kind, *chunk]):
                out.add(r[0])
    return out


# -- fully covered archives ------------------------------------------------------
#
# An archive whose every file is already on disk can be removed through the
# Changes screen. Two levels, so you always know which one an archive reaches:
#
#   exact    every file has a byte-for-byte copy outside any archive
#            (for example the folder you extracted the zip into);
#   similar  every file is on disk as an exact copy, the same photo with other
#            metadata, or a similar photo (recompressed or resized).
#
# Google Photos JSON sidecars, and small JSON files in a Takeout, are not
# counted (as in the coverage report); the removal screen says how many go with
# the archive.

LEVELS = {
    "exact": "100% exact",
    "similar": "100% exact or similar",
}
LEVEL_STATUSES = {"exact": {"exact"}, "similar": {"exact", "image", "similar"}}


def level_of(counts: dict, members: int, errors: int = 0) -> str | None:
    """The best level an archive reaches from its member counts, or None."""
    if not members or errors:
        return None
    if counts.get("exact", 0) == members:
        return "exact"
    if sum(counts.get(k, 0) for k in LEVEL_STATUSES["similar"]) == members:
        return "similar"
    return None


def reaches(level: str | None, wanted: str) -> bool:
    return level == "exact" or (level == "similar" and wanted == "similar")


_LIVE_MEMBERS = """
    SELECT m.id, m.dir, m.name, m.size, m.ext, hb.value AS hb, hi.value AS hi,
           sj.file_id IS NOT NULL AS is_sidecar, {status} AS status
    FROM files m
    LEFT JOIN hashes hb ON hb.file_id = m.id AND hb.kind = 'blake3'
    LEFT JOIN hashes hi ON hi.file_id = m.id AND hi.kind = 'img_exact'
    LEFT JOIN sidecar_json sj ON sj.file_id = m.id
    WHERE {LEAF_MEMBERS_OF_TOP}
""".replace("{LEAF_MEMBERS_OF_TOP}", LEAF_MEMBERS_OF_TOP)


def live_coverage(conn: sqlite3.Connection, file_id: int, threshold: int | None) -> dict:
    """One archive file's coverage worked out from the index now (not the
    saved counts): member statuses, its level, and the JSON files that are
    not counted."""
    a = conn.execute("SELECT error, kind, unstored, takeout_set FROM archives WHERE file_id = ?", (file_id,)).fetchone()
    takeout = a is not None and a["takeout_set"] is not None
    counts: dict[str, int] = defaultdict(int)
    members: list[sqlite3.Row] = []
    json_files = 0
    for r in conn.execute(_LIVE_MEMBERS.format(status=member_status_sql(":top", threshold)), {"top": file_id}):
        if not_counted(r, takeout):
            json_files += 1
            continue
        counts[r["status"]] += 1
        members.append(r)
    n = len(members)
    # Files inside that the index could not hold were never compared (issue #65).
    # A tar or 7z indexed before they were counted is not trusted until read again.
    unstored = None if a is None else a["unstored"]
    unknown = a is not None and unstored is None and a["kind"] != "zip"
    errors = 1 if a is None or a["error"] or (unstored or 0) > 0 or unknown else 0
    return {"counts": dict(counts), "members": n, "rows": members, "json_files": json_files,
            "level": level_of(counts, n, errors), "error": bool(errors), "unstored": unstored or 0,
            "unknown": unknown}


def _loose_copies(conn: sqlite3.Connection, member: sqlite3.Row, status: str, threshold: int | None) -> list:
    """Loose files that make ``member`` count as on disk, with their paths."""
    base = """SELECT f.id, f.size, f.mtime_ns, f.dir, f.name, r.path AS root_path FROM files f JOIN roots r ON r.id = f.root_id
              WHERE f.container_id = 0 AND f.state = 'present' AND r.enabled = 1 AND """
    if status == "exact":
        return conn.execute(base + "f.id IN (SELECT file_id FROM hashes WHERE kind = 'blake3' AND value = ?)",
                            (member["hb"],)).fetchall()
    if status == "image":
        return conn.execute(base + "f.id IN (SELECT file_id FROM hashes WHERE kind = 'img_exact' AND value = ?)",
                            (member["hi"],)).fetchall()
    if status == "similar" and threshold is not None and member["hi"] is not None:
        # Only a similar photo you chose to keep over this one in Review (issue
        # #66): looking alike is not enough to delete an original for it, the
        # loose one may be a recompressed copy or another shot of a burst.
        return conn.execute(base + """f.id IN (SELECT CASE WHEN sp.a = ? THEN sp.b ELSE sp.a END FROM similar_pairs sp
                                               WHERE (sp.a = ? OR sp.b = ?) AND sp.pdist <= ?)
                                      AND EXISTS (SELECT 1 FROM hashes y JOIN reviews rv
                                                    ON rv.key_a = MIN(?, y.value) AND rv.key_b = MAX(?, y.value)
                                                  WHERE y.file_id = f.id AND y.kind = 'img_exact'
                                                    AND rv.decision IN ('keep_a', 'keep_b') AND rv.keep = y.value)""",
                            (member["id"], member["id"], member["id"], int(threshold),
                             member["hi"], member["hi"])).fetchall()
    return []


def unreviewed_similar(conn: sqlite3.Connection, rows: list, threshold: int | None) -> sqlite3.Row | None:
    """The first member that counts only as a similar photo with no Review
    decision keeping the loose one, or None (issue #66)."""
    for m in rows:
        if m["status"] == "similar" and not _loose_copies(conn, m, "similar", threshold):
            return m
    return None


def _unchanged(r) -> bool:
    path = f"{r['root_path']}/{r['dir']}/{r['name']}" if r["dir"] else f"{r['root_path']}/{r['name']}"
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISREG(st.st_mode) and st.st_size == r["size"] and st.st_mtime_ns == r["mtime_ns"]


def uncovered_member(conn: sqlite3.Connection, file_id: int, level: str, threshold: int | None,
                     checkpoint=lambda: None, json_only_ok: bool = False,
                     exclude: set[int] | frozenset[int] = frozenset()) -> str | None:
    """Checked again just before an archive is removed: the first member that
    has no unchanged copy on disk at ``level``, as a reason, or None when
    every member has one. Each copy is looked at on disk, not only in the
    index: it must still be a regular file with the size and modified time
    of the scan."""
    cov = live_coverage(conn, file_id, threshold if level == "similar" else None)
    if cov["unstored"]:
        return (f"{cov['unstored']:,} file{'s' if cov['unstored'] != 1 else ''} inside could not be compared "
                "(a path that appears twice, or a name the index cannot hold)")
    if cov["unknown"]:
        return "it was indexed before repeated paths inside were counted; the next scan reads it again"
    if cov["error"]:
        return "the archive could not be read completely"
    if not cov["members"]:
        # A Takeout part with only Google's JSON files goes with its set.
        return None if json_only_ok and cov["json_files"] else "no files inside to compare"
    allowed = LEVEL_STATUSES[level]
    for m in cov["rows"]:
        checkpoint()
        where = f"{m['dir']}/{m['name']}" if m["dir"] else m["name"]
        if m["status"] not in allowed:
            return f"{where} is not on disk any more"
        # ``exclude``: loose files another waiting change will remove (issue #64)
        copies = _loose_copies(conn, m, m["status"], threshold)
        if m["status"] == "similar" and not copies:
            return f"{where} only looks like a photo on disk: keep that photo over it in Review first"
        if not any(_unchanged(r) for r in copies if r["id"] not in exclude):
            return f"{where}: its copy on disk changed or is gone"
    return None


# -- coverage after a change -------------------------------------------------------
#
# Found live (2026-12-07, Change #20 on ~1.9M files on an array disk): after a
# change the job worked out the coverage of every member of every archive that
# shares content with a changed file again: 3 minutes for 25 archives. A
# member's status only depends on the loose files and other archives' members
# with the same content (or a similar photo), so only the members that share
# content with a changed file can change. Their statuses are read before and
# after the change and each archive's counts move by the difference.

_COV_COLUMN = {"exact": "cov_exact", "image": "cov_image", "similar": "cov_similar", "archive": "cov_archive",
               "new": "cov_new", "unreadable": "cov_new"}


def members_sharing(conn: sqlite3.Connection, file_ids: set[int]) -> set[int]:
    """Archive members with the content (byte for byte, or the same photo) of
    one of ``file_ids``, or a similar photo of one: the members whose status a
    change of those files can change. CROSS JOIN keeps SQLite on the given
    files first (see archives_sharing)."""
    out: set[int] = set()
    ids = list(file_ids)
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        marks = ",".join("?" * len(chunk))
        out.update(r[0] for r in conn.execute(
            f"""SELECT DISTINCT m.id FROM hashes h CROSS JOIN hashes hm ON hm.kind = h.kind AND hm.value = h.value
                CROSS JOIN files m ON m.id = hm.file_id
                WHERE h.file_id IN ({marks}) AND h.kind IN ('blake3', 'img_exact') AND m.container_id != 0""",  # noqa: S608 - SC5
            chunk))
        for x, y in (("a", "b"), ("b", "a")):
            out.update(r[0] for r in conn.execute(
                f"""SELECT DISTINCT m.id FROM similar_pairs sp CROSS JOIN files m ON m.id = sp.{y}
                    WHERE sp.{x} IN ({marks}) AND m.container_id != 0""",  # noqa: S608 - SC5: fixed names, placeholders
                chunk))
    return out


def member_statuses(conn: sqlite3.Connection, member_ids: set[int], threshold: int | None) -> dict[int, tuple]:
    """(top-level archive, status, new bytes) of each leaf member that the
    coverage counts, as refresh_coverage counts it."""
    tops: dict[int, list[int]] = defaultdict(list)
    ids = list(member_ids)
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        for r in conn.execute(
            f"""SELECT m.id, COALESCE((SELECT p.container_id FROM files p WHERE p.id = m.container_id
                                       AND p.container_id != 0), m.container_id) AS top
                FROM files m WHERE m.id IN ({','.join('?' * len(chunk))}) AND m.container_id != 0
                  AND NOT EXISTS (SELECT 1 FROM files c WHERE c.container_id = m.id AND c.container_id != 0)""",  # noqa: S608 - SC5
                chunk):
            tops[r["top"]].append(r["id"])
    takeout = {}
    out: dict[int, tuple] = {}
    status_sql = member_status_sql(":top", threshold)
    for top, members in tops.items():
        if top not in takeout:
            row = conn.execute("SELECT takeout_set FROM archives WHERE file_id = ?", (top,)).fetchone()
            if row is None:
                continue  # not an archive the coverage counts
            takeout[top] = row[0] is not None
        for i in range(0, len(members), 500):
            chunk = members[i:i + 500]
            names = {f"i{n}": v for n, v in enumerate(chunk)}
            for r in conn.execute(
                f"""SELECT m.id, m.size, m.ext, sj.file_id IS NOT NULL AS is_sidecar, {status_sql} AS status
                    FROM files m
                    LEFT JOIN hashes hb ON hb.file_id = m.id AND hb.kind = 'blake3'
                    LEFT JOIN hashes hi ON hi.file_id = m.id AND hi.kind = 'img_exact'
                    LEFT JOIN sidecar_json sj ON sj.file_id = m.id
                    WHERE m.id IN ({','.join(':' + k for k in names)})""",  # noqa: S608 - SC5: generated names
                {"top": top, **names}):
                if not_counted(r, takeout[top]):
                    continue
                out[r["id"]] = (top, r["status"], r["size"] if r["status"] == "new" else 0)
    return out


class CoverageChange:
    """Around a change: ``CoverageChange(conn, ids, threshold)`` before its
    files are touched, :meth:`finish` after, which moves the saved coverage of
    the archives whose members share content with them."""

    def __init__(self, conn: sqlite3.Connection, file_ids: set[int], threshold: int | None):
        self.threshold = threshold
        self.members = members_sharing(conn, file_ids)
        self.before = member_statuses(conn, self.members, threshold)

    def finish(self, conn: sqlite3.Connection, skip: set[int] = frozenset()) -> set[int]:
        """Apply the difference, except to the archives in ``skip`` (worked out
        whole by the caller). Returns the archives whose counts moved."""
        after = member_statuses(conn, self.members, self.threshold)
        delta: dict[int, dict[str, int]] = defaultdict(lambda: defaultdict(int))
        for side, sign in ((self.before, -1), (after, 1)):
            for top, status, new_bytes in side.values():
                delta[top][_COV_COLUMN[status]] += sign
                delta[top]["new_bytes"] += sign * new_bytes
        rows = []
        for top, d in delta.items():
            if top in skip or not any(d.values()):
                continue
            rows.append((d["cov_exact"], d["cov_image"], d["cov_similar"], d["cov_archive"], d["cov_new"],
                         d["new_bytes"], top))
        if rows:
            with db.Tx(conn):
                conn.executemany(
                    "UPDATE archives SET cov_exact = cov_exact + ?, cov_image = cov_image + ?, "
                    "cov_similar = COALESCE(cov_similar, 0) + ?, cov_archive = cov_archive + ?, "
                    "cov_new = cov_new + ?, new_bytes = new_bytes + ? WHERE file_id = ?", rows)
        return {r[-1] for r in rows}
