"""Backup sets written by Duplicati, read through their own catalogs.

A Duplicati backup is a folder of zips: ``dblock`` volumes hold the data as
blocks of about 100 KB, named by the SHA-256 of their content; ``dlist``
files (one per backup version) list every backed-up file with its path, size,
date and the SHA-256 of the whole file; ``dindex`` files repeat what the
dblocks hold. Read like any zip, every block became a row of its own: about 3
scattered index pages per block, 1 to 2 minutes per 26 MB volume on an index
on an array disk, about 205 hours for 2 TB of volumes (2026-12-20). And a
block is a slice of a file, so it never matched a file on disk.

deedoop reads what the backup already says instead (nothing is skipped):

* **dblock**: only its table of contents (the zip's central directory, at the
  end of the file: one seek and about 50 KB). The block names alone tell what
  the set holds. A fixed-size sample of them (the :data:`SAMPLE` smallest
  hashes, a k-minimum-values sketch) estimates how much two sets share and
  shows a backup folder copied whole, without a row per block.
* **dlist**: streamed through a parser with a fixed buffer, each file saved
  once per set in ``backup_files`` (path, size, date, SHA-256). A dlist
  never changes once written, so each is read once.
* **dindex**: nothing more to learn from it; it is noted and not read.

The hints (same file kept by two sets, the same file twice in one set, a
file on disk that is probably or surely in a backup) are worked out by
:func:`refresh_hints` when a catalog changed, and saved for the Archives page.

Load (2026-12-20, about 83,500 volumes, 2 TB, 13 GB index on an array disk):
one seek and about 64 KB per dblock (5.3 GB, about 45 min at the 50% busy
target), each dlist once; writes are one row per volume and about 100 bytes
per distinct backed-up file, in batches; memory is one table of contents, a
4 MB parse buffer and at most :data:`BATCH` catalog entries.
"""

from __future__ import annotations

import base64
import binascii
import calendar
import datetime as dt
import io
import json
import os
import posixpath
import re
import sqlite3
import stat
import time
import zipfile
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field

from . import db, pace
from .archives import PacedFile
from .hashing import Expected, FileChanged, _drop_cache, _open
from .limits import ArchiveTooLarge, Budget
from .names import readable

# ``<prefix>-b<hex>.dblock.zip``, ``<prefix>-i<hex>.dindex.zip``,
# ``<prefix>-20240301T101010Z.dlist.zip``. The prefix is "duplicati" unless
# the backup set chose another one (--prefix). Encrypted volumes end in .aes
# and are not zips: they are hashed as plain files, as before.
VOLUME = re.compile(r"^(?P<prefix>.+)-(?:(?P<b>b[0-9a-f]+)\.dblock|(?P<i>i[0-9a-f]+)\.dindex|"
                    r"(?P<stamp>\d{8}T\d{6}Z)\.dlist)\.zip$", re.IGNORECASE)
SAMPLE = 4096          # block hashes kept per set: overlap estimates within about 2%
BATCH = 50_000         # catalog entries held before they are written (about 20 MB at most)
BUFFER = 1024 * 1024   # bytes of filelist.json read at a time
MAX_ENTRY = 4 * 1024 * 1024  # one catalog entry larger than this is refused (SC4)
MAX_MANIFEST = 64 * 1024
MAX_ENTRIES = 20_000_000     # entries in one dlist (SC4)


def volume_kind(name: str) -> tuple[str, str, str | None] | None:
    """(kind, prefix, version stamp) for a Duplicati volume's file name, else None."""
    m = VOLUME.match(name)
    if not m:
        return None
    kind = "dblock" if m["b"] else "dindex" if m["i"] else "dlist"
    return kind, m["prefix"], m["stamp"]


def hash_bytes(text: str) -> bytes | None:
    """A Duplicati hash (Base64, the URL-safe kind in file names) as bytes."""
    try:
        return base64.b64decode(text.replace("-", "+").replace("_", "/"), validate=True)
    except (binascii.Error, ValueError):
        return None


def sample_key(digest: bytes) -> int:
    return int.from_bytes(digest[:8], "big")


def pack(sample: list[int]) -> bytes:
    return b"".join(x.to_bytes(8, "big") for x in sample)


def unpack(blob: bytes | None) -> list[int]:
    if not blob:
        return []
    return [int.from_bytes(blob[i:i + 8], "big") for i in range(0, len(blob) - 7, 8)]


def merge(a: list[int], b) -> list[int]:
    """The SAMPLE smallest distinct values of both (a k-minimum-values sketch)."""
    return sorted(set(a).union(b))[:SAMPLE]


def estimate(sample: list[int], blocks: int) -> int:
    """Distinct blocks in a set, from its sample (exact below SAMPLE)."""
    if len(sample) < SAMPLE:
        return len(sample)
    return int((SAMPLE - 1) * 2**64 / (sample[-1] + 1))


def shared(a: list[int], b: list[int], na: int, nb: int) -> tuple[float, int]:
    """(Jaccard estimate, blocks both sets hold) for two sets with samples
    ``a``, ``b`` and ``na``, ``nb`` blocks. Exact when both are small."""
    if not a or not b:
        return 0.0, 0
    sa, sb = set(a), set(b)
    union = sorted(sa | sb)[:SAMPLE]
    both = sum(1 for x in union if x in sa and x in sb)
    j = both / len(union)
    if len(a) < SAMPLE and len(b) < SAMPLE:
        return j, len(sa & sb)
    return j, int(round(j * (na + nb) / (1 + j)))


# -- reading volumes -------------------------------------------------------------


@dataclass
class Contents:
    """What a dblock's table of contents says."""
    manifest: dict | None
    blocks: list[int] = field(default_factory=list)  # sample keys of every block
    bytes: int = 0                                    # their uncompressed size


def _open_checked(path: str, exp: Expected):
    fd = _open(path)
    f = os.fdopen(fd, "rb")
    st = os.fstat(f.fileno())
    if st.st_size != exp.size or st.st_mtime_ns != exp.mtime_ns or not stat.S_ISREG(st.st_mode):
        f.close()
        raise FileChanged()
    pace.spend(0, files=1)
    return f


def _still(f, exp: Expected) -> None:
    st = os.fstat(f.fileno())
    if st.st_size != exp.size or st.st_mtime_ns != exp.mtime_ns:
        raise FileChanged()


def _manifest(zf: zipfile.ZipFile) -> dict | None:
    try:
        info = zf.getinfo("manifest")
    except KeyError:
        return None
    if info.file_size > MAX_MANIFEST:
        return None
    try:
        data = json.loads(zf.read(info).decode("utf-8-sig"))
    except (ValueError, UnicodeDecodeError, zipfile.BadZipFile, OSError):
        return None
    return data if isinstance(data, dict) else None


def read_contents(path: str, exp: Expected) -> Contents:
    """A dblock's table of contents and manifest: no block is decompressed."""
    f = _open_checked(path, exp)
    try:
        with zipfile.ZipFile(PacedFile(f)) as zf:  # reads the central directory only
            infos = zf.infolist()
            if len(infos) > 10 * BATCH:
                raise ArchiveTooLarge(f"too large to index safely: more than {10 * BATCH:,} blocks in one volume")
            out = Contents(_manifest(zf))
            for info in infos:
                if info.is_dir() or info.filename == "manifest":
                    continue
                digest = hash_bytes(info.filename)
                if digest is None or len(digest) < 8:
                    continue
                out.blocks.append(sample_key(digest))
                out.bytes += info.file_size
        _still(f, exp)
        _drop_cache(f.fileno())
        return out
    finally:
        f.close()


def manifest_of(path: str, exp: Expected) -> dict | None:
    f = _open_checked(path, exp)
    try:
        with zipfile.ZipFile(PacedFile(f)) as zf:
            return _manifest(zf)
    finally:
        f.close()


@dataclass
class Entry:
    path: str
    size: int
    mtime: int | None
    sha256: bytes


def _when(text) -> int | None:
    if not isinstance(text, str):
        return None
    try:
        return calendar.timegm(dt.datetime.strptime(text, "%Y%m%dT%H%M%SZ").timetuple())
    except ValueError:
        return None


def _entries(stream, budget: Budget, checkpoint: Callable | None) -> Iterator[dict]:
    """Each object of a JSON array, read BUFFER bytes at a time: the whole list
    is never in memory (a backup of millions of files lists hundreds of MB)."""
    text = io.TextIOWrapper(stream, encoding="utf-8-sig")
    dec = json.JSONDecoder()
    buf, pos, started = "", 0, False

    def more() -> bool:
        nonlocal buf, pos
        if checkpoint:
            checkpoint()
        chunk = text.read(BUFFER)
        if not chunk:
            return False
        budget.read(len(chunk))
        buf = buf[pos:] + chunk
        pos = 0
        return True

    while True:
        while pos < len(buf) and buf[pos] in " \t\r\n,":
            pos += 1
        if pos >= len(buf):
            if not more():
                return
            continue
        if not started:
            if buf[pos] != "[":
                raise ValueError("filelist.json is not a list")
            started, pos = True, pos + 1
            continue
        if buf[pos] == "]":
            return
        try:
            obj, end = dec.raw_decode(buf, pos)
        except json.JSONDecodeError:
            if len(buf) - pos > MAX_ENTRY:
                raise ArchiveTooLarge("too large to index safely: one catalog entry is over 4 MB") from None
            if not more():
                raise ValueError("filelist.json ends in the middle of an entry") from None
            continue
        if end - pos > MAX_ENTRY:
            raise ArchiveTooLarge("too large to index safely: one catalog entry is over 4 MB")
        pos = end
        if isinstance(obj, dict):
            yield obj


def read_catalog(path: str, exp: Expected, checkpoint: Callable | None = None
                 ) -> tuple[dict | None, Iterator[Entry] | None]:
    """A dlist's manifest and its files, streamed; (None, None) when it has no
    manifest (not Duplicati's). The file must stay as it was for the
    iterator's whole life (FileChanged at the end otherwise)."""
    f = _open_checked(path, exp)
    zf = None
    try:
        zf = zipfile.ZipFile(PacedFile(f))
        manifest = _manifest(zf)
        if manifest is None:
            zf.close()
            f.close()
            return None, None
        info = zf.getinfo("filelist.json")
    except BaseException:
        if zf is not None:
            zf.close()
        f.close()
        raise

    def files() -> Iterator[Entry]:
        try:
            budget = Budget(exp.size)
            n = 0
            with zf.open(info) as stream:
                for obj in _entries(stream, budget, checkpoint):
                    if obj.get("type") != "File":
                        continue
                    n += 1
                    if n > MAX_ENTRIES:
                        raise ArchiveTooLarge(f"too large to index safely: more than {MAX_ENTRIES:,} files listed")
                    digest = hash_bytes(obj.get("hash") or "")
                    p, size = obj.get("path"), obj.get("size")
                    if not isinstance(p, str) or not isinstance(size, int) or digest is None:
                        continue
                    yield Entry(readable(p), size, _when(obj.get("time")), digest)
            _still(f, exp)
            _drop_cache(f.fileno())
        finally:
            zf.close()
            f.close()

    return manifest, files()


def base_name(path: str) -> str:
    """The file name of a backed-up path (Windows or Unix)."""
    return posixpath.basename(path.replace("\\", "/"))


# -- the scan phase ----------------------------------------------------------------


def candidates(conn: sqlite3.Connection, settings: dict, in_scope: Callable[[sqlite3.Row], bool],
               disk: str | None = None) -> list[sqlite3.Row]:
    """Duplicati volumes not read yet (or read again: their set lost a volume
    or a version, or the file changed). Sets that lost one start again first."""
    _restart_stale(conn)
    rows = conn.execute(
        """SELECT f.id, f.size, f.dev, f.inode, f.mtime_ns, f.dir, f.name, r.disk, r.path AS root_path,
                   r.user_path, r.id AS root_id, NULL AS before, NULL AS resume_at, 1 AS backup
            FROM files f NOT INDEXED JOIN roots r ON r.id = f.root_id
            WHERE f.state = 'present' AND r.enabled = 1 AND f.container_id = 0 AND f.ext = 'zip'
              AND (f.name LIKE '%.dblock.zip' OR f.name LIKE '%.dindex.zip' OR f.name LIKE '%.dlist.zip')
              AND NOT EXISTS (SELECT 1 FROM backup_volumes v WHERE v.file_id = f.id)
              AND (? IS NULL OR r.disk = ?)
            ORDER BY r.disk, r.path, f.dir, f.name""",  # SC5: placeholders only
        (disk, disk)).fetchall()
    return [r for r in rows if volume_kind(r["name"]) and in_scope(r)]


def _restart_stale(conn: sqlite3.Connection) -> None:
    """A set that lost a volume or a version (Duplicati compacted it or its
    retention removed an old version) has a sample and a catalog that may
    hold what is gone: forget them, so its volumes are read again. Paced
    batches; the volumes' tables of contents and catalogs are small."""
    stale = [r[0] for r in conn.execute("SELECT id FROM backup_sets WHERE stale = 1")]
    for sid in stale:
        while True:
            with db.Tx(conn):
                n = conn.execute(
                    "DELETE FROM backup_files WHERE id IN "
                    "(SELECT id FROM backup_files WHERE set_id = ? LIMIT 10000)", (sid,)).rowcount
            if not n:
                break
        with db.Tx(conn):
            conn.execute("DELETE FROM backup_volumes WHERE set_id = ?", (sid,))
            conn.execute("UPDATE backup_sets SET stale = 0, sample = NULL, blocks = 0, block_bytes = 0, volumes = 0, "
                         "versions = 0, hints_at = NULL WHERE id = ?", (sid,))


@dataclass
class _SetState:
    id: int
    sample: set[int] = field(default_factory=set)
    blocks: int = 0
    bytes: int = 0
    volumes: int = 0
    versions: int = 0
    manifest: dict | None = None

    def add(self, keys: list[int]) -> None:
        self.sample.update(keys)
        if len(self.sample) > 2 * SAMPLE:
            self.sample = set(sorted(self.sample)[:SAMPLE])


class Reader:
    """Reads one disk's Duplicati volumes. What it learns waits in memory and
    is written every ``SAVE_EVERY`` seconds and at the end, in one short
    transaction (the volumes read, their sets' samples and counts, and the
    block rows an older version wrote for them, removed)."""

    def __init__(self, conn: sqlite3.Connection, status, save_every: float):
        self.conn, self.st, self.save_every = conn, status, save_every
        self.sets: dict[tuple[str, str], _SetState] = {}
        self.volumes: list[tuple] = []
        self.last = time.monotonic()
        self.catalog_changed = False

    def _set(self, row, prefix: str) -> _SetState:
        folder = row["user_path"] + ("/" + row["dir"] if row["dir"] else "")
        key = (folder, prefix)
        s = self.sets.get(key)
        if s is None:
            with db.Tx(self.conn):
                self.conn.execute("INSERT OR IGNORE INTO backup_sets(folder, prefix) VALUES (?, ?)", key)
            sid = self.conn.execute("SELECT id FROM backup_sets WHERE folder = ? AND prefix = ?", key).fetchone()[0]
            s = self.sets[key] = _SetState(sid)
        return s

    def read(self, row, path: str, checkpoint: Callable | None) -> bool:
        """Read one volume. False when it is not a Duplicati volume after all
        (no manifest): the caller reads it as an ordinary archive."""
        kind, prefix, _stamp = volume_kind(row["name"])  # type: ignore[misc]
        exp = Expected(row["size"], row["mtime_ns"])
        if kind == "dblock":
            got = read_contents(path, exp)
            if got.manifest is None:
                self._note(row, None, "other", 0, 0)
                return False
            s = self._set(row, prefix)
            s.add(got.blocks)
            s.blocks += len(got.blocks)
            s.bytes += got.bytes
            s.volumes += 1
            s.manifest = s.manifest or got.manifest
            self._note(row, s, kind, len(got.blocks), got.bytes)
        elif kind == "dindex":
            # What a dindex says, the dblocks' own tables of contents say too.
            manifest = manifest_of(path, exp)
            if manifest is None:
                self._note(row, None, "other", 0, 0)
                return False
            s = self._set(row, prefix)
            self._note(row, s, kind, 0, 0)
        else:
            manifest, files = read_catalog(path, exp, checkpoint)
            if manifest is None or files is None:
                self._note(row, None, "other", 0, 0)
                return False
            s = self._set(row, prefix)
            s.manifest = manifest
            self.save()  # its catalog is written in its own batches, after what waits
            n = self._catalog(s, files, _stamp or "")
            s.versions += 1
            self._note(row, s, kind, n, 0)
            self.catalog_changed = True
        if time.monotonic() - self.last >= self.save_every:
            self.save()
        return True

    def _catalog(self, s: _SetState, files: Iterator[Entry], stamp: str) -> int:
        """Save a dlist's files, in batches sorted the way the table is (each
        batch touches its pages in order). A file an older version already
        listed writes nothing; the oldest version seen is kept."""
        batch: list[tuple] = []
        n = 0
        last = time.monotonic()

        def write() -> None:
            nonlocal batch, last
            if batch:
                batch.sort()
                with db.Tx(self.conn):
                    self.conn.executemany(
                        "INSERT INTO backup_files(set_id, path, sha256, name, size, mtime, first_seen) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT (set_id, path, sha256) DO UPDATE "
                        "SET first_seen = excluded.first_seen WHERE excluded.first_seen < backup_files.first_seen",
                        batch)
            batch, last = [], time.monotonic()

        for e in files:
            n += 1
            batch.append((s.id, e.path, e.sha256, base_name(e.path), e.size, e.mtime, stamp))
            if len(batch) >= BATCH or time.monotonic() - last >= self.save_every:
                write()
        write()
        return n

    def _note(self, row, s: _SetState | None, kind: str, blocks: int, nbytes: int, error: str | None = None) -> None:
        self.volumes.append((row["id"], s.id if s else None, kind, blocks, nbytes, time.time(), error))

    def failed(self, row, error: str) -> None:
        """A volume that could not be read: noted with why, read again only
        when it changes (or its set starts again)."""
        kind = (volume_kind(row["name"]) or ("other",))[0]
        self._note(row, None, kind, 0, 0, error[:300])

    def save(self) -> None:
        if not self.volumes:
            self.last = time.monotonic()
            return
        with db.Tx(self.conn):
            for s in self.sets.values():
                if not (s.volumes or s.versions or s.manifest):
                    continue
                old = self.conn.execute("SELECT sample FROM backup_sets WHERE id = ?", (s.id,)).fetchone()
                sample = merge(unpack(old[0] if old else None), s.sample)
                m = s.manifest or {}
                self.conn.execute(
                    "UPDATE backup_sets SET sample = ?, blocks = blocks + ?, block_bytes = block_bytes + ?, "
                    "volumes = volumes + ?, versions = versions + ?, "
                    "block_hash = COALESCE(?, block_hash), file_hash = COALESCE(?, file_hash), "
                    "block_size = COALESCE(?, block_size), read_at = ? WHERE id = ?",
                    (pack(sample), s.blocks, s.bytes, s.volumes, s.versions, _text(m.get("BlockHash")),
                     _text(m.get("FileHash")), m.get("Blocksize") if isinstance(m.get("Blocksize"), int) else None,
                     time.time(), s.id))
                s.sample, s.blocks, s.bytes, s.volumes, s.versions, s.manifest = set(), 0, 0, 0, 0, None
            for fid, sid, *_ in self.volumes:
                if sid is None:
                    continue  # not Duplicati's: read as an ordinary archive, its rows stay
                # Block rows an older deedoop wrote for this volume (one row per
                # block): gone with it, a volume at a time, in this paced write.
                self.conn.execute("DELETE FROM files WHERE container_id = ? AND container_id != 0", (fid,))
                self.conn.execute("DELETE FROM archives WHERE file_id = ?", (fid,))
            self.conn.executemany(
                "INSERT OR REPLACE INTO backup_volumes(file_id, set_id, kind, blocks, bytes, read_at, error) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)", self.volumes)
        self.volumes = []
        self.last = time.monotonic()


def _text(v) -> str | None:
    return v[:40] if isinstance(v, str) else None


# -- hints, saved for the Archives page --------------------------------------------


def hints_due(conn: sqlite3.Connection) -> bool:
    """A set was read (or a disk file proved to be in one) since its hints were saved."""
    return conn.execute("SELECT 1 FROM backup_sets WHERE (volumes > 0 OR versions > 0) "
                        "AND (hints_at IS NULL OR read_at > hints_at) LIMIT 1").fetchone() is not None


def refresh_hints(conn: sqlite3.Connection, checkpoint: Callable | None = None) -> None:
    """Work out each set's hints and save them: what it shares with the other
    sets (from the samples: a few KB each), and from its catalog the files
    another set also keeps, files listed twice, and files on disk with the
    same name, size and date (probably the same) or the same SHA-256 (surely).
    Run when a volume or a catalog was read; reads the small backup tables
    and, for the name check, the files of the sizes a catalog lists."""
    sets = conn.execute("SELECT id, folder, sample, blocks, block_bytes, volumes FROM backup_sets "
                        "WHERE volumes > 0 OR versions > 0").fetchall()
    samples = {r["id"]: unpack(r["sample"]) for r in sets}
    rows = []
    for r in sets:
        if checkpoint:
            checkpoint()
        sid = r["id"]
        mine = samples[sid]
        na = estimate(mine, r["blocks"]) or r["blocks"]
        avg = r["block_bytes"] / r["blocks"] if r["blocks"] else 0
        shares = []
        for o in sets:
            if o["id"] == sid or not samples[o["id"]]:
                continue
            nb = estimate(samples[o["id"]], o["blocks"]) or o["blocks"]
            j, both = shared(mine, samples[o["id"]], na, nb)
            if both:
                shares.append({"set": o["id"], "folder": o["folder"], "blocks": both,
                               "pct": min(100, 100 * both // na) if na else 0, "bytes": int(both * avg),
                               "same": j >= 0.99 and abs(r["volumes"] - o["volumes"]) <= max(1, r["volumes"] // 100)})
        shares.sort(key=lambda x: -x["blocks"])
        files, file_bytes = conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(size), 0) FROM backup_files WHERE set_id = ?", (sid,)).fetchone()
        twice = conn.execute(
            "SELECT COUNT(*) FROM backup_files b WHERE set_id = ? AND EXISTS (SELECT 1 FROM backup_files o "
            "WHERE o.sha256 = b.sha256 AND o.set_id = b.set_id AND o.path != b.path)", (sid,)).fetchone()[0]
        other = conn.execute(
            "SELECT COUNT(*) FROM backup_files b WHERE set_id = ? AND EXISTS (SELECT 1 FROM backup_files o "
            "WHERE o.sha256 = b.sha256 AND o.set_id != b.set_id)", (sid,)).fetchone()[0]
        # from the few SHA-256 rows (one per disk file found in a catalog), not a
        # look-up in the big hash index per catalog file
        surely = conn.execute(
            "SELECT COUNT(*) FROM backup_files WHERE set_id = ? AND sha256 IN (SELECT h.value FROM hashes h "
            "JOIN files f ON f.id = h.file_id WHERE h.kind = 'sha256' AND f.state = 'present' "
            "AND f.container_id = 0)", (sid,)).fetchone()[0]
        probably = _probably_on_disk(conn, sid, checkpoint)
        rows.append((json.dumps(shares[:10]), files, file_bytes, twice, other, probably, surely, time.time(), sid))
    if rows:
        with db.Tx(conn):
            conn.executemany(
                "UPDATE backup_sets SET shares = ?, files = ?, file_bytes = ?, twice = ?, other_sets = ?, "
                "on_disk = ?, confirmed = ?, hints_at = ? WHERE id = ?", rows)


def _probably_on_disk(conn: sqlite3.Connection, sid: int, checkpoint: Callable | None) -> int:
    """Files of the set with a file on disk of the same name and size (and
    date, when the catalog has one). Read in ranges of sizes, smallest first,
    so each page of the files' size index is read once."""
    n, low = 0, -1
    while True:
        if checkpoint:
            checkpoint()
        sizes = [r[0] for r in conn.execute(
            "SELECT DISTINCT size FROM backup_files WHERE set_id = ? AND size > ? ORDER BY size LIMIT 2000",
            (sid, low))]
        if not sizes:
            return n
        n += conn.execute(
            """SELECT COUNT(*) FROM backup_files b
               WHERE b.set_id = ? AND b.size BETWEEN ? AND ?
                 AND EXISTS (SELECT 1 FROM files f WHERE f.size = b.size AND f.state = 'present'
                             AND f.container_id = 0 AND f.name = b.name
                             AND (b.mtime IS NULL OR f.mtime_ns / 1000000000 = b.mtime))""",
            (sid, sizes[0], sizes[-1])).fetchone()[0]
        low = sizes[-1]


# -- SHA-256 proof while a file is read anyway -----------------------------------


def wants_sha256(conn: sqlite3.Connection, size: int) -> bool:
    """A catalog lists a file of this size: worth a SHA-256 while it is read."""
    return conn.execute("SELECT 1 FROM backup_files WHERE size = ? LIMIT 1", (size,)).fetchone() is not None


def in_a_catalog(conn: sqlite3.Connection, digest: bytes) -> bool:
    return conn.execute("SELECT 1 FROM backup_files WHERE sha256 = ? LIMIT 1", (digest,)).fetchone() is not None


def any_catalog(conn: sqlite3.Connection) -> bool:
    return conn.execute("SELECT 1 FROM backup_files LIMIT 1").fetchone() is not None


# -- the Archives page ---------------------------------------------------------------


def set_list(conn: sqlite3.Connection) -> list[dict]:
    """The backup sets, with the hints saved by the last scan. Small rows only:
    the samples and catalogs are not read here."""
    out = []
    for r in conn.execute(
            "SELECT id, folder, prefix, blocks, block_bytes, volumes, versions, block_size, file_hash, read_at, "
            "shares, files, file_bytes, twice, other_sets, on_disk, confirmed, hints_at FROM backup_sets "
            "WHERE volumes > 0 OR versions > 0 ORDER BY folder, prefix"):
        e = dict(r)
        try:
            e["shares"] = json.loads(r["shares"]) if r["shares"] else []
        except ValueError:
            e["shares"] = []
        e["copies"] = [s for s in e["shares"] if s.get("same")]
        out.append(e)
    return out
