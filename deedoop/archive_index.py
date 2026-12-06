"""Scan phases for milestone 3: index archives, pair Takeout sidecars and
compute how much of each archive is already on disk."""

from __future__ import annotations

import os
import sqlite3
import stat
import time
from collections import defaultdict

from . import db
from .archives import ARCHIVE_EXTS, JSON_LIMIT, Member, archive_kind, parse_sidecar, read_archive, takeout_part
from .control import Stopped
from .hashing import Expected, FileChanged, _open
from .limits import ArchiveTooLarge
from .metadata import METADATA_EXTS
from .names import readable
from .scanner import ext_of

# Version 2 (milestone 4) adds perceptual hashes for photos inside archives;
# archives indexed by an older version are read once more.
ARCHIVE_VERSION = 2
# Archives that a photo inside made fail as a whole before v0.26.1 (the EXIF
# rotation bug, see imaging.upright) are opened again by the next scan.
RETRY_ERROR = "TypeError: bad operand type for abs()%"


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


def archive_candidates(conn: sqlite3.Connection, settings: dict, disk: str | None = None) -> list[sqlite3.Row]:
    exts = sorted(ARCHIVE_EXTS)
    rows = conn.execute(
        f"""SELECT f.id, f.size, f.dev, f.inode, f.mtime_ns, f.dir, f.name, r.disk, r.path AS root_path,
                   r.user_path, r.id AS root_id,
                   (SELECT COALESCE(a.error, '') FROM archives a WHERE a.file_id = f.id) AS before
            FROM files f NOT INDEXED JOIN roots r ON r.id = f.root_id
            WHERE f.state = 'present' AND r.enabled = 1 AND f.container_id = 0
              AND f.ext IN ({",".join("?" * len(exts))})
              AND NOT EXISTS (SELECT 1 FROM archives a WHERE a.file_id = f.id AND a.version >= ?
                              AND (a.error IS NULL OR a.error NOT LIKE ?)
                              -- a tar or 7z indexed before left-out members were counted is
                              -- read once more (issue #65); a zip's list is checked in place
                              AND (a.unstored IS NOT NULL OR a.kind = 'zip'))
              {"AND r.disk = ?" if disk is not None else ""}
            ORDER BY r.disk, r.path, f.dir, f.name""",  # SC5: placeholders only
        [*exts, ARCHIVE_VERSION if settings.get("similar_matching") else 1, RETRY_ERROR,
         *([disk] if disk is not None else [])],
    ).fetchall()
    paths = settings["takeout_paths"]
    out = []
    for r in rows:
        if not archive_kind(r["name"]):
            continue
        rel = f"{r['dir']}/{r['name']}" if r["dir"] else r["name"]
        if settings["archives_everywhere"] or is_takeout_download(r["name"]) or in_scope(
            paths, f"{r['user_path']}/{rel}", f"{r['root_path']}/{rel}"
        ):
            out.append(r)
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
              AND f.size <= {JSON_LIMIT}
              AND NOT EXISTS (SELECT 1 FROM sidecar_json s WHERE s.file_id = f.id)
              AND NOT EXISTS (SELECT 1 FROM hashes h WHERE h.file_id = f.id AND h.kind = 'json_none')
              {"AND r.disk = ?" if disk is not None else ""}""",  # SC5: placeholders only
        [disk] if disk is not None else [],
    ).fetchall()
    out = []
    for r in rows:
        rel = f"{r['dir']}/{r['name']}" if r["dir"] else r["name"]
        if in_takeout_folder(f"{r['user_path']}/{rel}") or in_scope(
                paths, f"{r['user_path']}/{rel}", f"{r['root_path']}/{rel}"):
            out.append(r)
    return out


def archive_disk(ctx, disk: str, phase: str, rows: list[sqlite3.Row], settings: dict) -> None:
    st, control = ctx.status, ctx.control
    conn = db.connect(ctx.db_path)
    base = 0  # bytes of the archives already read
    try:
        for row in rows:
            control.checkpoint()
            path = os.path.join(row["root_path"], row["dir"], row["name"])
            st.disk(disk, state="opening archives", current=path)
            if row["before"] is not None:  # opened before: say why it is read again
                st.log("info", f"{path}: opening it again, " + (
                    "the last try failed on the photo EXIF bug fixed in 0.26.1" if row["before"]
                    else "it was indexed before photos inside archives were compared"))
            error = None
            size = row["size"]

            def at(pos: int, base: int = base, size: int = size) -> None:  # a 50 GB Takeout zip moves too
                st.disk(disk, done_bytes=base + min(max(pos, 0), size))

            try:
                members = read_archive(path, Expected(row["size"], row["mtime_ns"]), control.checkpoint, at)
            except FileChanged:
                base += size
                st.disk(disk, done_bytes=base)
                continue  # the next scan will see the change
            except ArchiveTooLarge as e:
                members, error = [], str(e)
            except Stopped:
                raise  # Stop or the schedule, not a damaged archive
            except Exception as e:  # noqa: BLE001 - a damaged archive must not stop the scan
                members, error = [], readable(f"{type(e).__name__}: {e}")[:300]
            if error:
                st.log("warn", f"{path}: {error}")
            odd = [m.path for top in members for m in top.walk() if m.odd_name]
            if odd:
                st.log("warn", f"{path}: {len(odd):,} name{'s' if len(odd) > 1 else ''} inside "
                               f"{'are' if len(odd) > 1 else 'is'} not valid UTF-8, read as Windows-1252 "
                               f"(first: {odd[0]})")
            # Its last byte is read: the progress is at this archive's end while the
            # contents go into the index, so the state says what the time goes on.
            st.disk(disk, state="saving to the index", done_bytes=base + size)
            try:
                skipped = _store_patiently(conn, row, members, ctx.job_id, error, st, path)
                for entry in skipped[:20]:
                    st.log("warn", f"{path}: skipped {entry}")
            except (sqlite3.DataError, sqlite3.IntegrityError, ValueError) as e:
                # contents the index cannot hold: note the archive as unreadable, go on with the next
                error = f"could not save its contents ({type(e).__name__}: {e})"[:300]
                st.log("warn", f"{path}: {error}")
                store_archive(conn, row, [], ctx.job_id, error)
            base += size
            st.disk(disk, done_bytes=base)
            st.add(disk, "done_files", 1)
        st.disk(disk, state="done", current="")
    finally:
        conn.close()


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


def _store_patiently(conn, row, members, run_id, error, st, path) -> list[str]:
    for attempt in range(1, STORE_TRIES + 1):
        try:
            return store_archive(conn, row, members, run_id, error)
        except sqlite3.OperationalError as e:
            if attempt == STORE_TRIES or not ("locked" in str(e) or "busy" in str(e)):
                raise
            st.log("warn", f"{path}: the index is busy, saving what was read again ({attempt + 1} of {STORE_TRIES})")
    raise AssertionError("unreachable")  # pragma: no cover


def store_archive(conn: sqlite3.Connection, row: sqlite3.Row, members: list[Member], run_id: int,
                  error: str | None) -> list[str]:
    """Save one archive and its members. Returns the members that could not be
    saved: they are left out, the rest of the archive is kept."""
    kind = archive_kind(row["name"])
    tp = takeout_part(row["name"])
    takeout_set = f"{row['root_id']}:{row['dir']}/{tp[0]}" if tp else None
    if takeout_set is None and any(m.path.startswith("Takeout/") for m in members[:50]):
        takeout_set = f"{row['root_id']}:{row['dir']}/{row['name']}"  # a single-part Takeout
    now = time.time()
    skipped: list[str] = []
    with db.Tx(conn):
        # A retry after a crash. "AND container_id != 0" lets SQLite use the members-only
        # index: without it this read the whole files table once per archive (12 min on
        # a 2.6M-file index on the array, while the archive showed 100%).
        conn.execute(DROP_MEMBERS, (row["id"],))
        _insert_members(conn, row, row["id"], members, run_id, skipped)
        conn.execute(
            "INSERT OR REPLACE INTO archives(file_id, kind, takeout_set, part, members, unpacked, indexed_at, error, "
            "version, unstored) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (row["id"], kind, takeout_set, tp[1] if tp else None, _count(members),
             sum(m.size for m in members), now, error, ARCHIVE_VERSION, len(skipped)),
        )
    return skipped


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

MEMBER_STATUS = f"""
    CASE
      WHEN m.error IS NOT NULL OR hb.value IS NULL THEN 'unreadable'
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
                     only: set[int] | None = None) -> None:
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
    for aid, (unstored, takeout) in archives.items():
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


def archives_sharing(conn: sqlite3.Connection, file_ids: set[int]) -> set[int]:
    """Top-level archives with a member whose content (byte for byte, or the
    same photo) one of ``file_ids`` has: their coverage may have changed when
    those files changed (issue #76).

    CROSS JOIN keeps SQLite on the given files first. With a plain JOIN and a
    long IN list, the planner (no ANALYZE) walked every hash of the index and
    probed the list for each: about a billion lookups for 500 files, hours
    after a change on a 2M-file index on an array disk."""
    out: set[int] = set()
    ids = list(file_ids)
    for i in range(0, len(ids), 500):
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
