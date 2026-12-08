"""What a scan changed, so its end rebuilds only that (frugal rule, 2026-12-08).

A scan used to rebuild every duplicate group, every similar-photo and media
pair, the coverage of every archive and every page total, even when its walk
found nothing new. On a 2M-file index on an array disk that was tens of minutes
of reads and writes for nothing. Now each step that changes what the groups
are built from notes it here, in the ``scan_dirty`` table, in the same
transaction as its own write:

- the walk notes the BLAKE3 and image-data hashes of files it found changed,
  moved or gone (before their rows change), and a flag that files changed;
- the hash phases note the hashes they add;
- other phases note a flag for what they feed (media groups, archive coverage).

At the end of the scan (engine.regroup) the groups of those keys are rebuilt,
pairs only when fingerprints changed, coverage only for the archives that share
those keys, and nothing at all when nothing was noted. The table is emptied
once the groups are rebuilt, so a stopped scan's notes carry over to the next
one. It stays small: a few keys per changed file.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass, field

KEY_KINDS = ("blake3", "img_exact")

# Flags. FILES: a file was added, changed, moved or dropped. PHOTO_PAIRS: a
# photo fingerprint was added or dropped. MEDIA: a song or video's details or
# fingerprint changed. COVERAGE: archive sidecars changed. FULL: something the
# keys cannot describe (an archive's contents): rebuild every group.
FILES, PHOTO_PAIRS, MEDIA, COVERAGE, FULL = "files", "photo_pairs", "media", "coverage", "full"
FLAGS = (FILES, PHOTO_PAIRS, MEDIA, COVERAGE, FULL)

# Past this many keys a partial rebuild reads more than a full one would.
PARTIAL_LIMIT = 200_000

# What a phase feeds when it did any work (run_queue notes it).
PHASE_FLAGS = {
    "archives": (FULL,),
    "sidecars": (COVERAGE,),
    "probe": (MEDIA,),
    "hash_stream": (MEDIA,),
    "fp_audio": (MEDIA,),
    "fp_video": (MEDIA,),
    "hash_image": (PHOTO_PAIRS,),
    "hash_similar": (PHOTO_PAIRS,),
}

_CHUNK = 400


def flag(conn: sqlite3.Connection, *names: str) -> None:
    conn.executemany("INSERT OR IGNORE INTO scan_dirty(kind, value) VALUES ('flag', ?)",
                     [(n.encode(),) for n in names])


def _full(conn: sqlite3.Connection) -> bool:
    return conn.execute("SELECT 1 FROM scan_dirty WHERE kind = 'flag' AND value = ?", (FULL.encode(),)).fetchone() \
        is not None


def _cap(conn: sqlite3.Connection) -> None:
    """Past PARTIAL_LIMIT keys every group is rebuilt anyway: keep the flag and
    drop the keys, so the table never grows with the index (a first scan)."""
    if conn.execute("SELECT COUNT(*) FROM scan_dirty").fetchone()[0] > PARTIAL_LIMIT:
        flag(conn, FULL)
        conn.execute("DELETE FROM scan_dirty WHERE kind != 'flag'")


def note_values(conn: sqlite3.Connection, values: Iterable[tuple[str, bytes]]) -> None:
    """Hash values a phase just wrote: (kind, value) pairs; other kinds are left out."""
    if _full(conn):
        return
    rows = {(k, bytes(v)) for k, v in values if k in KEY_KINDS and isinstance(v, bytes | bytearray | memoryview)}
    if rows:
        conn.executemany("INSERT OR IGNORE INTO scan_dirty(kind, value) VALUES (?, ?)", list(rows))
        _cap(conn)


def note_files(conn: sqlite3.Connection, ids: Iterable[int]) -> None:
    """Files about to change, move or be dropped: the keys of the groups they are
    in now, and flags for the pairs, media groups and archives they feed. Reads
    their own hash rows through the primary key, never other files. Call it in
    the transaction that changes them, before the change."""
    lst = list(ids)
    if not lst:
        return
    flag(conn, FILES)
    if _full(conn):
        return
    found: set[str] = set()
    for i in range(0, len(lst), _CHUNK):
        chunk = lst[i:i + _CHUNK]
        marks = ",".join("?" * len(chunk))
        conn.execute(
            f"INSERT OR IGNORE INTO scan_dirty(kind, value) SELECT kind, value FROM hashes "  # noqa: S608 - SC5: placeholders only
            f"WHERE file_id IN ({marks}) AND kind IN ('blake3', 'img_exact')", chunk)
        found.update(r[0] for r in conn.execute(
            f"SELECT DISTINCT kind FROM hashes WHERE file_id IN ({marks}) AND kind IN ('phash', 'mkey')",  # noqa: S608 - SC5
            chunk))
        if conn.execute(f"SELECT 1 FROM av WHERE file_id IN ({marks}) LIMIT 1", chunk).fetchone():  # noqa: S608 - SC5
            found.add("mkey")
        if conn.execute(f"SELECT 1 FROM archives WHERE file_id IN ({marks}) LIMIT 1", chunk).fetchone():  # noqa: S608
            found.add("archive")
    _flags_for(conn, found)
    _cap(conn)


def note_folder(conn: sqlite3.Connection, root_id: int, d: str) -> None:
    """Every file in folder ``d`` of a root and below it is about to be dropped
    (the folder is gone): as note_files, through the folder index."""
    rng = ("root_id = ? AND dir >= ? AND dir < ? AND (dir = ? OR dir >= ?) "
           "AND state = 'present' AND container_id = 0")
    args = (root_id, d, d + "0", d, d + "/")
    flag(conn, FILES)
    if _full(conn):
        return
    conn.execute(f"INSERT OR IGNORE INTO scan_dirty(kind, value) SELECT h.kind, h.value FROM files f "  # noqa: S608 - SC5: fixed text
                 f"CROSS JOIN hashes h ON h.file_id = f.id AND h.kind IN ('blake3', 'img_exact') WHERE {rng}", args)
    found: set[str] = set()
    found.update(r[0] for r in conn.execute(
        f"SELECT DISTINCT h.kind FROM files f CROSS JOIN hashes h ON h.file_id = f.id "  # noqa: S608 - SC5: fixed text
        f"AND h.kind IN ('phash', 'mkey') WHERE {rng}", args))
    if conn.execute(f"SELECT 1 FROM files f CROSS JOIN av ON av.file_id = f.id WHERE {rng} LIMIT 1",  # noqa: S608
                    args).fetchone():
        found.add("mkey")
    if conn.execute(f"SELECT 1 FROM files f CROSS JOIN archives a ON a.file_id = f.id WHERE {rng} LIMIT 1",  # noqa: S608
                    args).fetchone():
        found.add("archive")
    _flags_for(conn, found)
    _cap(conn)


def _flags_for(conn: sqlite3.Connection, found: set[str]) -> None:
    names = []
    if "phash" in found:
        names.append(PHOTO_PAIRS)
    if "mkey" in found:
        names.append(MEDIA)
    if "archive" in found:
        names.append(FULL)  # its members go with it: their keys are not read here
    if names:
        flag(conn, *names)


@dataclass
class Dirty:
    keys: dict[str, set[bytes]] = field(default_factory=lambda: {k: set() for k in KEY_KINDS})
    flags: set[str] = field(default_factory=set)

    @property
    def empty(self) -> bool:
        return not self.flags and not any(self.keys.values())

    @property
    def full(self) -> bool:
        return FULL in self.flags


def read(conn: sqlite3.Connection) -> Dirty:
    """What was noted; at most PARTIAL_LIMIT keys are ever held (see _cap)."""
    d = Dirty()
    if conn.execute("SELECT COUNT(*) FROM scan_dirty").fetchone()[0] > PARTIAL_LIMIT:
        d.flags.add(FULL)
        d.flags.update(bytes(v).decode() for (v,) in conn.execute("SELECT value FROM scan_dirty WHERE kind = 'flag'"))
        return d
    for kind, value in conn.execute("SELECT kind, value FROM scan_dirty"):
        if kind == "flag":
            d.flags.add(bytes(value).decode())
        elif kind in d.keys:
            d.keys[kind].add(bytes(value))
    return d


def clear(conn: sqlite3.Connection) -> None:
    conn.execute("DELETE FROM scan_dirty")


# -- candidates of the phases: only files the scan can have new work for ----------------
#
# A phase's candidate query used to read every file of the index on each disk
# (NOT INDEXED, a planner trap otherwise) to find the few without its result.
# When the last scan finished with the same settings, the only files that can
# lack a result are the ones added or changed since (last_seen_run, files_seen)
# and those whose read failed (files_error): the query then starts from those.


def set_since(conn: sqlite3.Connection, since: int | None) -> None:
    """Narrow this connection's candidate queries to files touched after job
    ``since`` (None: every file). The value goes through a temporary table, so
    no SQL text carries it (SC5)."""
    conn.execute("CREATE TEMP TABLE IF NOT EXISTS _since (v INTEGER NOT NULL)")
    conn.execute("DELETE FROM temp._since")
    if since is not None:
        conn.execute("INSERT INTO temp._since(v) VALUES (?)", (int(since),))
    conn.since = since  # type: ignore[attr-defined]


TOUCHED_IDS = ("SELECT id FROM files INDEXED BY files_seen WHERE last_seen_run > (SELECT v FROM temp._since) "
               "UNION SELECT id FROM files INDEXED BY files_error WHERE error IS NOT NULL")


def narrow(conn: sqlite3.Connection, alias: str = "f", extra: str = "") -> str:
    """An ``AND …`` that keeps the candidates of a phase that looks at one file
    at a time to the touched files (or "" when the connection is not narrowed).
    ``extra``: a further ``UNION SELECT …`` of ids, such as archives to resume."""
    if getattr(conn, "since", None) is None:
        return ""
    return f" AND {alias}.id IN ({TOUCHED_IDS}{extra})"


def anything_touched(conn: sqlite3.Connection) -> bool:
    """For the phases that compare files across disks: whether any file was
    touched since (or failed to read). True when the connection is not narrowed."""
    if getattr(conn, "since", None) is None:
        return True
    return conn.execute(f"SELECT 1 FROM ({TOUCHED_IDS}) LIMIT 1").fetchone() is not None  # noqa: S608 - SC5: fixed text
