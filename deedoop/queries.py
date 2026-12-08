"""Read-only queries behind the dashboard, the duplicates report and exports."""

from __future__ import annotations

import csv
import io
import json
import os
import sqlite3
import threading
import time
from collections import OrderedDict
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from .archives import archive_kind
from .av import VIDEO_EXTS, plays_in_browser
from .categories import category
from .imaging import THUMB_EXTS
from .scanners import METHOD_LABELS


def index_stats(conn: sqlite3.Connection, db_path: Path | None, with_total: bool = True) -> dict:
    """The dashboard's numbers. Seconds on a big index: pages read them through
    summaries.py. ``with_total=False`` leaves out the reclaimable total (0), for
    callers that add up wasted_by_category instead of reading the groups twice."""
    row = conn.execute(
        # files_root_state covers this: one pass over a narrow index, not the whole table (UI speed)
        """SELECT COUNT(*) AS files, COALESCE(SUM(f.size), 0) AS bytes
           FROM roots r CROSS JOIN files f INDEXED BY files_root_state ON f.root_id = r.id
           WHERE f.state = 'present' AND r.enabled = 1 AND f.container_id = 0"""
    ).fetchone()
    g = conn.execute(
        "SELECT COUNT(*) AS groups, COALESCE(SUM(wasted), 0) AS wasted, COALESCE(SUM(file_count), 0) AS dup_files, "
        "MAX(built_at) AS built_at FROM groups WHERE method = 'exact' AND wasted > 0"
    ).fetchone()
    gi = conn.execute(
        "SELECT COUNT(*) AS groups, COALESCE(SUM(wasted), 0) AS wasted FROM groups WHERE method = 'image' AND wasted > 0"
    ).fetchone()
    gm = conn.execute(
        "SELECT COUNT(*) AS groups, COALESCE(SUM(wasted), 0) AS wasted FROM groups WHERE method = 'media' AND wasted > 0"
    ).fetchone()
    avc = conn.execute("SELECT COALESCE(SUM(kind = 'video'), 0), COALESCE(SUM(kind = 'audio'), 0) FROM av "
                       "WHERE error IS NULL").fetchone()
    gs = conn.execute(
        "SELECT COUNT(*) AS groups, COALESCE(SUM(wasted), 0) AS wasted, COALESCE(SUM(pending), 0) AS pending "
        "FROM groups WHERE method = 'similar'"
    ).fetchone()
    gms = conn.execute(
        "SELECT COUNT(*) AS groups, COALESCE(SUM(wasted), 0) AS wasted, COALESCE(SUM(pending), 0) AS pending "
        "FROM groups WHERE method = 'media_similar'"
    ).fetchone()
    total = conn.execute(f"WITH eff AS ({EFFECTIVE_GROUPS}) SELECT COALESCE(SUM(wasted), 0) FROM eff").fetchone()[0] \
        if with_total else 0
    media = conn.execute("SELECT COUNT(*), COUNT(taken_at) FROM media").fetchone()
    hashed = conn.execute("SELECT COUNT(*) FROM hashes WHERE kind = 'blake3'").fetchone()[0]
    errors = conn.execute("SELECT COUNT(*) FROM files WHERE error IS NOT NULL AND state = 'present'").fetchone()[0]
    arch = conn.execute(
        "SELECT COUNT(*), COALESCE(SUM(a.members), 0), COALESCE(SUM(a.cov_new), 0) FROM archives a "
        "CROSS JOIN files f ON f.id = a.file_id WHERE f.state = 'present' AND f.container_id = 0"
    ).fetchone()
    size = 0  # db_path None: the index sizes are read by the page, live (totals.py)
    for suffix in ("", "-wal", "-shm") if db_path is not None else ():
        try:
            size += os.path.getsize(str(db_path) + suffix)
        except OSError:
            pass
    return {
        "files": row["files"], "bytes": row["bytes"], "groups": g["groups"], "wasted": g["wasted"],
        "dup_files": g["dup_files"], "built_at": g["built_at"], "full_hashed": hashed,
        "errors": errors, "index_bytes": size,
        "appdata_bytes": appdata_bytes(Path(db_path).parent) if db_path is not None else 0,
        "image_groups": gi["groups"], "image_wasted": gi["wasted"], "total_wasted": total,
        "media_groups": gm["groups"], "media_wasted": gm["wasted"], "videos": avc[0], "songs": avc[1],
        "media": media[0], "media_dated": media[1],
        "similar_groups": gs["groups"], "similar_wasted": gs["wasted"], "similar_pending": gs["pending"],
        "media_similar_groups": gms["groups"], "media_similar_wasted": gms["wasted"],
        "media_similar_pending": gms["pending"],
        "archives": arch[0], "archive_members": arch[1], "archive_new": arch[2],
    }


_APPDATA_CACHE: dict[str, tuple[float, int]] = {}
APPDATA_CACHE_SECONDS = 60.0


def appdata_bytes(config_dir: Path) -> int:
    """Everything deedoop keeps in its appdata folder: the index, the thumbnail
    cache and the TLS files. Walked at most once a minute, since the dashboard
    asks on every load and the thumbnail cache can hold many small files."""
    key, now = str(config_dir), time.monotonic()
    hit = _APPDATA_CACHE.get(key)
    if hit and now - hit[0] < APPDATA_CACHE_SECONDS:
        return hit[1]
    total, stack = 0, [key]
    while stack:
        try:
            with os.scandir(stack.pop()) as it:
                for e in it:
                    try:
                        if e.is_dir(follow_symlinks=False):
                            stack.append(e.path)
                        elif e.is_file(follow_symlinks=False):
                            total += e.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
        except OSError:
            continue
    _APPDATA_CACHE[key] = (now, total)
    return total


# Exact groups that an image or media group already covers would count the
# same space twice; the "effective" set keeps image and media groups and the
# other exact ones.
EFFECTIVE_GROUPS = """
    SELECT g.* FROM groups g
    WHERE g.method IN ('image', 'media')
       OR (g.method = 'exact' AND NOT EXISTS (
            SELECT 1 FROM group_members m
            JOIN group_members m2 ON m2.file_id = m.file_id
            JOIN groups gi ON gi.id = m2.group_id AND gi.method IN ('image', 'media')
            WHERE m.group_id = g.id))
"""


def wasted_by_category(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        f"WITH eff AS ({EFFECTIVE_GROUPS}) SELECT category, COUNT(*) AS groups, SUM(wasted) AS wasted FROM eff "
        "GROUP BY category ORDER BY wasted DESC"
    ).fetchall()


def per_disk(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        """SELECT r.disk, COALESCE(SUM(c.files), 0) AS files, COALESCE(SUM(c.bytes), 0) AS bytes,
                  MAX(r.last_scan_at) AS last_scan_at, COUNT(*) AS roots
           FROM roots r LEFT JOIN (
               SELECT root_id, COUNT(*) AS files, SUM(size) AS bytes FROM files INDEXED BY files_root_state
               WHERE state = 'present' AND container_id = 0 GROUP BY root_id) c ON c.root_id = r.id
           WHERE r.enabled = 1 GROUP BY r.disk"""
    ).fetchall()


def root_counts(conn: sqlite3.Connection) -> dict[int, int]:
    return {
        r[0]: r[1]
        for r in conn.execute(
            "SELECT root_id, COUNT(*) FROM files INDEXED BY files_root_state "
            "WHERE state = 'present' AND container_id = 0 GROUP BY root_id")
    }


METHODS = METHOD_LABELS  # every method; scanners.methods(settings) says which are on

# Archive members are shown as "archive path › member path". Members are
# nested one level at most, so two joins reach the top-level archive.
CONTAINER_JOINS = """LEFT JOIN files c1 ON c1.id = f.container_id
                     LEFT JOIN files c2 ON c2.id = c1.container_id"""
CONTAINER_COLS = "f.container_id, c1.dir AS c1_dir, c1.name AS c1_name, c2.dir AS c2_dir, c2.name AS c2_name"
SEP = " › "


def _join(d: str, n: str) -> str:
    return f"{d}/{n}" if d else n


def rel_path(r) -> str:
    """Root-relative path of a file; for an archive member, the archive's
    path and the path inside it."""
    rel = _join(r["dir"], r["name"])
    if not r["container_id"]:
        return rel
    inner = _join(r["c1_dir"], r["c1_name"])
    if r["c2_name"] is not None:
        return _join(r["c2_dir"], r["c2_name"]) + SEP + inner + SEP + rel
    return inner + SEP + rel


def can_thumb(r) -> bool:
    """Whether /thumb can show this file: photos (loose or in a top-level zip)
    and loose videos, from a frame ffmpeg takes, whether or not a browser can
    play them. Videos inside archives are never extracted (SC4)."""
    if r["ext"] in VIDEO_EXTS:
        return not r["container_id"]
    if r["ext"] not in THUMB_EXTS:
        return False
    if not r["container_id"]:
        return True
    # Only members of a top-level zip can be read on their own.
    return r["c2_name"] is None and archive_kind(r["c1_name"] or "") == "zip"


@dataclass
class GroupFilter:
    method: str = "exact"
    category: str = ""
    q: str = ""
    min_size: int = 0
    disk: str = ""
    group: int = 0
    archives: bool = False  # include groups whose extra copies are all inside archives
    page: int = 1
    per_page: int = 50
    matched: bool = False  # set by match_once: the groups of q/disk are in temp.dup_match

    def match_once(self, conn: sqlite3.Connection) -> None:
        """Work out the groups matching ``q`` or ``disk`` once, into a temporary
        table of this connection, for the count and the page that follow."""
        if not (self.q or self.disk):
            return
        sub, args = self.member_match()
        conn.execute("CREATE TEMP TABLE IF NOT EXISTS dup_match (group_id INTEGER PRIMARY KEY)")
        conn.execute("DELETE FROM temp.dup_match")
        conn.execute(f"INSERT OR IGNORE INTO temp.dup_match(group_id) {sub}", args)  # noqa: S608 - SC5: placeholders only
        self.matched = True

    def unfiltered(self) -> bool:
        """Every group of the method: its totals are the method's counts."""
        return not (self.group or self.archives or self.category or self.min_size or self.q or self.disk)

    def where(self) -> tuple[str, list]:
        clauses, args = ["g.method = ?"], [self.method if self.method in METHODS else "exact"]
        if self.group:
            clauses.append("g.id = ?")
            args.append(self.group)
        elif not self.archives:
            clauses.append("g.wasted > 0")
        if self.category:
            clauses.append("g.category = ?")
            args.append(self.category)
        if self.min_size:
            clauses.append("g.size >= ?")
            args.append(self.min_size)
        if self.q or self.disk:
            if self.matched:
                clauses.append("g.id IN (SELECT group_id FROM temp.dup_match)")
            else:
                sub, sargs = self.member_match()
                clauses.append(f"g.id IN ({sub})")
                args += sargs
        return " AND ".join(clauses), args

    def category_only(self) -> bool:
        """Only a category: its totals are saved with the method's counts."""
        return bool(self.category) and not (self.group or self.archives or self.min_size or self.q or self.disk)

    def member_match(self) -> tuple[str, list]:
        """The groups with a copy whose path contains ``q`` or that sits on
        ``disk``, as a subquery of group ids.

        It reads the files once, in the order they are stored, and looks up
        the groups of the matching ones only. Asking each group in turn
        whether one of its copies matched (EXISTS) looked every copy of every
        group up one by one: 260 s from a busy array disk on a 2M-file index,
        against about 30 s for one pass over the files (2026-12-07)."""
        cond, args = [], []
        if self.q:
            cond.append("(r.user_path || '/' || COALESCE(c1.dir || '/' || c1.name || '/', '') || f.dir || '/' "
                        "|| f.name) LIKE ? ESCAPE '\\'")
            args.append("%" + _like_escape(self.q) + "%")
        if self.disk:
            cond.append("r.disk = ?")
            args.append(self.disk)
        if self.q:
            src = ("files f NOT INDEXED JOIN roots r ON r.id = f.root_id "
                   "LEFT JOIN files c1 ON c1.id = f.container_id")
        else:  # a disk alone: its files from the index, never the other disks' rows
            src = "roots r CROSS JOIN files f INDEXED BY files_root_state ON f.root_id = r.id AND f.state = 'present'"
        sql = (f"SELECT gm.group_id FROM {src} CROSS JOIN group_members gm ON gm.file_id = f.id "
               f"WHERE {' AND '.join(cond)}")
        return sql, args


GROUP_COUNT_CAP = 1000
"""A filtered Duplicates list counts its groups up to this many ("1,000+"):
counting every match of a filter read every group of the method."""


def count_groups(conn: sqlite3.Connection, flt: GroupFilter, cap: int | None = None) -> tuple[int, int, bool]:
    """Groups the filter matches and the space they waste, counted up to
    ``cap`` (GROUP_COUNT_CAP) groups, biggest first; True when there are more."""
    cap = GROUP_COUNT_CAP if cap is None else cap
    where, args = flt.where()
    n, wasted = conn.execute(
        f"SELECT COUNT(*), COALESCE(SUM(wasted), 0) FROM (SELECT g.wasted FROM groups g WHERE {where} "
        "ORDER BY g.wasted DESC LIMIT ?)", args + [cap + 1]).fetchone()
    if n > cap:
        return cap, wasted, True
    return n, wasted, False


def _like_escape(s: str) -> str:
    return s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def list_groups(conn: sqlite3.Connection, flt: GroupFilter,
                known: tuple[int, int] | None = None) -> tuple[list[sqlite3.Row], int, int]:
    """One page of groups, with the number of groups and the space they waste.
    ``known``: those two totals already counted (a page summary), not read again."""
    where, args = flt.where()
    total, wasted = known or conn.execute(
        f"SELECT COUNT(*), COALESCE(SUM(wasted), 0) FROM groups g WHERE {where}", args
    ).fetchone()
    rows = conn.execute(
        f"SELECT g.* FROM groups g WHERE {where} ORDER BY g.wasted DESC, g.id LIMIT ? OFFSET ?",
        args + [flt.per_page, (max(flt.page, 1) - 1) * flt.per_page],
    ).fetchall()
    return rows, total, wasted


def group_members(conn: sqlite3.Connection, group_ids: list[int]) -> dict[int, list[dict]]:
    if not group_ids:
        return {}
    marks = ",".join("?" * len(group_ids))
    out: dict[int, list[dict]] = {g: [] for g in group_ids}
    rows = conn.execute(
        f"""SELECT m.group_id, g.method, f.id, f.dir, f.name, f.size, f.mtime_ns, f.dev, f.inode, f.nlink, f.ext,
                   r.disk, r.path AS root_path, r.user_path,
                   md.taken_at, md.camera, COALESCE(md.width, av.width) AS width,
                   COALESCE(md.height, av.height) AS height, md.gps_lat, md.gps_lon, {CONTAINER_COLS},
                   av.artist, av.album, av.title, av.track, av.year, av.genre, av.has_cover, av.tags AS tag_count,
                   av.container, av.duration, av.vcodec, av.acodec, av.bitrate, av.kind,
                   (SELECT value FROM hashes h WHERE h.file_id = f.id AND h.kind = 'blake3') AS full
            FROM group_members m JOIN groups g ON g.id = m.group_id
            JOIN files f ON f.id = m.file_id JOIN roots r ON r.id = f.root_id
            LEFT JOIN media md ON md.file_id = f.id LEFT JOIN av ON av.file_id = f.id {CONTAINER_JOINS}
            WHERE m.group_id IN ({marks})
            ORDER BY m.group_id, f.container_id != 0, f.size DESC, r.user_path, f.dir, f.name""",
        group_ids,
    ).fetchall()
    for r in rows:
        rel = rel_path(r)
        member = bool(r["container_id"])
        out[r["group_id"]].append({
            "width": r["width"], "height": r["height"],
            "file_id": r["id"],
            "disk": r["disk"],
            "path": f"{r['root_path']}/{rel}",
            "user_path": f"{r['user_path']}/{rel}",
            "mtime": r["mtime_ns"] / 1e9,
            "phys": ("m", r["id"]) if member else (r["dev"], r["inode"]),
            "in_archive": member,
            "nlink": r["nlink"],
            "size": r["size"],
            "ext": r["ext"],
            "thumb": can_thumb(r),
            "taken_at": r["taken_at"],
            "camera": r["camera"],
            "dims": f"{r['width']}×{r['height']}" if r["width"] and r["height"] else None,
            "gps": f"{r['gps_lat']:.5f}, {r['gps_lon']:.5f}" if r["gps_lat"] is not None else None,
            "full": r["full"].hex()[:12] if r["full"] else "",
            "method": r["method"], "tag_count": r["tag_count"] or 0,
            "artist": r["artist"], "album": r["album"], "title": r["title"], "track": r["track"],
            "year": r["year"], "genre": r["genre"], "cover": "cover art" if r["has_cover"] else None,
            "container": container_label(r["container"], r["ext"]),
            "codecs": " + ".join(c for c in (r["vcodec"], r["acodec"]) if c) or None,
            "duration": fmt_duration(r["duration"]),
            "seconds": r["duration"], "kind": r["kind"], "vcodec": r["vcodec"], "acodec": r["acodec"],
            "bitrate": r["bitrate"], "kbps": f"{r['bitrate'] // 1000:,} kb/s" if r["bitrate"] else None,
        })
    for members in out.values():
        seen: dict[tuple, int] = {}
        for m in members:
            seen[m["phys"]] = seen.get(m["phys"], 0) + 1
        for m in members:
            m["hardlinked"] = seen[m["phys"]] > 1
        # Fields that differ between members, for the metadata diff.
        diff = {k for k in DIFF_FIELDS if len({m[k] for m in members}) > 1}
        for m in members:
            m["differs"] = diff
            m["keeper"] = False
        if members:
            max(members, key=suggested_rank)["keeper"] = True
    return out


DIFF_FIELDS = ("size", "taken_at", "camera", "dims", "gps", "full",
               "artist", "album", "title", "track", "year", "genre", "cover", "container",
               "duration", "codecs", "kbps")
# What a "Same recording, other tags" group shows for each copy.
MEDIA_FIELDS = (("title", "title"), ("artist", "artist"), ("album", "album"), ("track", "track"),
                ("year", "year"), ("genre", "genre"), ("cover", "cover art"), ("taken_at", "date"),
                ("gps", "GPS"), ("container", "container"))


def suggested_rank(m) -> tuple:
    """The suggested keeper. Photos: highest resolution, then largest file.
    Same recording: most complete tags, then largest file."""
    if m["method"] == "media":
        from .media_index import media_rank

        return media_rank(m)
    if m["method"] == "media_similar":
        from .media_similar import keeper_rank as media_keeper

        return media_keeper(m)
    from .similar import keeper_rank

    return keeper_rank(m)


def container_label(fmt: str | None, ext: str) -> str | None:
    """ffprobe's 'mov,mp4,m4a,3gp,3g2,mj2' is not helpful: say the file type instead."""
    if not fmt:
        return None
    return {"matroska,webm": "Matroska", "mov,mp4,m4a,3gp,3g2,mj2": "MP4/QuickTime"}.get(fmt, fmt.split(",")[0].upper()) \
        + f" (.{ext})"


def fmt_duration(sec: float | None) -> str | None:
    if not sec:
        return None
    s = int(round(sec))
    h, rem = divmod(s, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def same_path_on_two_disks(conn: sqlite3.Connection, limit: int = 500) -> list[sqlite3.Row]:
    """Files with the same share-relative path on more than one disk. Unraid
    shows only one of them under /mnt/user."""
    return conn.execute(
        """SELECT r.share, f.dir, f.name, GROUP_CONCAT(r.disk, ', ') AS disks, COUNT(*) AS n,
                  MIN(f.size) AS min_size, MAX(f.size) AS max_size
           FROM files f JOIN roots r ON r.id = f.root_id
           WHERE f.state = 'present' AND r.enabled = 1 AND r.share IS NOT NULL AND f.container_id = 0
           GROUP BY r.share, f.dir, f.name HAVING COUNT(DISTINCT r.disk) > 1
           ORDER BY r.share, f.dir, f.name LIMIT ?""",
        (limit,),
    ).fetchall()


def file_errors(conn: sqlite3.Connection, limit: int = 200) -> list[sqlite3.Row]:
    return conn.execute(
        """SELECT r.path AS root_path, f.dir, f.name, f.error FROM files f JOIN roots r ON r.id = f.root_id
           WHERE f.error IS NOT NULL AND f.state = 'present' ORDER BY f.id LIMIT ?""",
        (limit,),
    ).fetchall()


EXPORT_COLUMNS = ["group_id", "method", "key", "size", "copies", "wasted", "category",
                  "disk", "user_path", "physical_path", "file_size", "mtime", "hardlinked", "in_archive", "taken_at", "camera"]


def _export_rows(conn: sqlite3.Connection, flt: GroupFilter) -> Iterator[dict]:
    where, args = flt.where()
    import datetime as dt

    ids = [r[0] for r in conn.execute(f"SELECT g.id FROM groups g WHERE {where} ORDER BY g.wasted DESC, g.id", args)]
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        groups = {r["id"]: r for r in conn.execute(
            f"SELECT * FROM groups WHERE id IN ({','.join('?' * len(chunk))})", chunk)}
        members = group_members(conn, chunk)
        for gid in chunk:
            g = groups[gid]
            for m in members[gid]:
                yield {
                    "group_id": gid, "method": g["method"], "key": g["key"], "size": g["size"],
                    "copies": g["copies"], "wasted": g["wasted"], "category": g["category"],
                    "disk": m["disk"], "user_path": m["user_path"], "physical_path": m["path"],
                    "mtime": dt.datetime.fromtimestamp(m["mtime"]).isoformat(timespec="seconds"),
                    "hardlinked": m["hardlinked"], "in_archive": m["in_archive"], "file_size": m["size"],
                    "taken_at": m["taken_at"], "camera": m["camera"],
                }


def csv_cell(v):
    """A10: a file name such as ``=HYPERLINK(...)`` must not become a formula
    when the export is opened in a spreadsheet, so text starting with
    ``= + - @``, a tab or a carriage return gets a leading apostrophe."""
    if isinstance(v, str) and v[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + v
    return v


def export_csv(conn: sqlite3.Connection, flt: GroupFilter) -> Iterator[str]:
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=EXPORT_COLUMNS)
    w.writeheader()
    for row in _export_rows(conn, flt):
        w.writerow({k: csv_cell(v) for k, v in row.items()})
        if buf.tell() > 64 * 1024:
            yield buf.getvalue()
            buf.seek(0)
            buf.truncate()
    yield buf.getvalue()


def export_json(conn: sqlite3.Connection, flt: GroupFilter) -> Iterator[str]:
    """One JSON document: ``{"groups": [{..., "files": [...]}, ...]}``."""
    yield '{"groups": ['
    current, first = None, True
    for row in _export_rows(conn, flt):
        gid = row["group_id"]
        f = {k: row[k] for k in ("disk", "user_path", "physical_path", "file_size", "mtime", "hardlinked",
                                 "in_archive", "taken_at", "camera")}
        if current is None or current["group_id"] != gid:
            if current is not None:
                yield ("" if first else ",") + json.dumps(current)
                first = False
            current = {k: row[k] for k in ("group_id", "method", "key", "size", "copies", "wasted", "category")}
            current["files"] = []
        current["files"].append(f)
    if current is not None:
        yield ("" if first else ",") + json.dumps(current)
    yield "]}"


# -- browse -------------------------------------------------------------------


@dataclass
class BrowseFilter:
    loc: str = ""  # "share:<name>" or "root:<id>"
    dir: str = ""
    q: str = ""
    kind: str = ""
    year: str = ""
    camera: str = ""
    no_gps: bool = False
    no_date: bool = False
    dups: bool = False
    artist: str = ""   # milestone 7: music and video
    album: str = ""
    codec: str = ""
    length: str = ""   # a key of LENGTHS
    page: int = 1
    per_page: int = 100

    @property
    def flat(self) -> bool:
        """Any filter turns the folder view into a search over the folder's subtree."""
        return bool(self.q or self.kind or self.year or self.camera or self.no_gps or self.no_date or self.dups
                    or self.artist or self.album or self.codec or self.length)


# Duration filter: label and range in seconds.
LENGTHS = {"short": ("under 1 minute", 0, 60), "song": ("1 to 10 minutes", 60, 600),
           "long": ("10 to 60 minutes", 600, 3600), "film": ("over an hour", 3600, 10**9)}


def locations(conn: sqlite3.Connection) -> list[dict]:
    out, seen = [], set()
    for r in conn.execute("SELECT * FROM roots WHERE enabled = 1 ORDER BY source DESC, share, path"):
        if r["share"]:
            if r["share"] in seen:
                continue
            seen.add(r["share"])
            out.append({"key": f"share:{r['share']}", "label": r["share"], "user_path": r["user_path"]})
        else:
            out.append({"key": f"root:{r['id']}", "label": r["path"], "user_path": r["user_path"]})
    return out


def loc_roots(conn: sqlite3.Connection, loc: str) -> tuple[list[int], str]:
    kind, _, val = loc.partition(":")
    if kind == "share":
        rows = conn.execute("SELECT id, user_path FROM roots WHERE enabled = 1 AND share = ?", (val,)).fetchall()
    elif kind == "root" and val.isdigit():
        rows = conn.execute("SELECT id, user_path FROM roots WHERE enabled = 1 AND id = ?", (int(val),)).fetchall()
    else:
        rows = []
    return [r["id"] for r in rows], (rows[0]["user_path"] if rows else "")


def _subtree(d: str, by_name: bool = False) -> tuple[str, list]:
    """SQL matching ``f.dir`` equal to ``d`` or below it, as one range of the
    files index: ``d`` up to ``d0`` ('0' sorts right after '/'), so SQLite reads
    only that part. Sibling folders such as ``d 2`` sort inside the range too
    and the last test drops them.

    ``by_name``: a name search. At the top of a share the range is then every
    folder: it still names ``dir``, so SQLite walks the (root_id, dir, name)
    index and tests the name there, reading a file's row only when its name
    matches (a fifth of the disk reads of files_root_state, which reads every
    row). Without a name to test, files_root_state is the cheaper walk: it
    holds the state, so it answers the other filters' counts on its own."""
    if not d:
        return ("f.dir >= ?", [""]) if by_name else ("1", [])
    return "(f.dir >= ? AND f.dir < ? AND (f.dir = ? OR f.dir >= ?))", [d, d + "0", d, d + "/"]


# The unary + keeps SQLite off files_root_state for these two tests: that index
# leads with (root_id, state, container_id), so it looks like the best match, but
# it holds every file of a disk in size order and a folder's files are spread all
# over it. The (root_id, dir, name) index reads just the folder (Browse speed).
LOOSE = "+f.state = 'present' AND +f.container_id = 0"


FILE_COLUMNS = """
    f.id, f.dir, f.name, f.size, f.mtime_ns, f.ext, r.disk, r.user_path, r.path AS root_path, {CONTAINER_COLS},
    md.taken_at, md.camera, COALESCE(md.width, av.width) AS width, COALESCE(md.height, av.height) AS height,
    COALESCE(av.duration, md.duration) AS duration, md.gps_lat, md.gps_lon,
    av.artist, av.album, av.title, av.track, av.vcodec, av.acodec, av.kind AS av_kind,
    EXISTS (SELECT 1 FROM group_members gm WHERE gm.file_id = f.id) AS in_group
""".replace("{CONTAINER_COLS}", CONTAINER_COLS)


def _flat_where(flt: BrowseFilter, roots: list[int]) -> tuple[list[str], list]:
    """Filters over a folder and everything below it (the search view)."""
    rmarks = ",".join("?" * len(roots))
    sub, sargs = _subtree(flt.dir, by_name=bool(flt.q))
    where, args = [f"f.root_id IN ({rmarks})", LOOSE, sub], roots + sargs
    w, a = _filters(flt)
    return where + w, args + a


def _filters(flt: BrowseFilter) -> tuple[list[str], list]:
    """The search filters alone, without the folder."""
    from .categories import exts_for

    where: list[str] = []
    args: list = []
    if flt.q:
        where.append("f.name LIKE ? ESCAPE '\\'")
        args.append("%" + _like_escape(flt.q) + "%")
    if flt.kind:
        exts = exts_for(flt.kind)
        if flt.kind == "other":
            from .categories import EXT_TO_CAT

            exts = sorted(EXT_TO_CAT)
            where.append(f"f.ext NOT IN ({','.join('?' * len(exts))})")
        else:
            where.append(f"f.ext IN ({','.join('?' * len(exts))})")
        args += exts
    if flt.year:
        where.append("substr(md.taken_at, 1, 4) = ?")
        args.append(flt.year)
    if flt.camera:
        where.append("md.camera = ?")
        args.append(flt.camera)
    # IN, like dups below: tested on the file's id from the index walk, against
    # a small index of the photo details, before the file's row is read. The
    # photo details read row by row took 350 s for one "no GPS" page on a cold
    # array disk (found live, 0.42.0).
    if flt.no_gps:
        where.append("f.id IN (SELECT file_id FROM media WHERE gps_lat IS NULL)")
    if flt.no_date:
        where.append("f.id IN (SELECT file_id FROM media WHERE taken_at IS NULL)")
    if flt.dups:
        # IN, not EXISTS: SQLite tests IN on group_members_file before it reads
        # the file's row, so a disk with few duplicates costs an index walk
        # instead of reading every row (13 times fewer disk reads on 2M files).
        where.append("f.id IN (SELECT file_id FROM group_members)")
    if flt.artist:
        where.append("(av.artist = ? OR av.album_artist = ?)")
        args += [flt.artist, flt.artist]
    if flt.album:
        where.append("av.album = ?")
        args.append(flt.album)
    if flt.codec:
        where.append("(av.vcodec = ? OR av.acodec = ?)")
        args += [flt.codec, flt.codec]
    if flt.length in LENGTHS:
        _label, lo, hi = LENGTHS[flt.length]
        where.append("COALESCE(av.duration, md.duration) >= ? AND COALESCE(av.duration, md.duration) < ?")
        args += [lo, hi]
    return where, args


BROWSE_JOINS = ("FROM files f JOIN roots r ON r.id = f.root_id LEFT JOIN media md ON md.file_id = f.id "
                "LEFT JOIN av ON av.file_id = f.id " + CONTAINER_JOINS)


def selection(conn: sqlite3.Connection, flt: BrowseFilter, limit: int = 0) -> list[sqlite3.Row]:
    """Every loose file in the folder and below it that matches the filters
    (at most ``limit`` when it is set)."""
    roots, _ = loc_roots(conn, flt.loc)
    if not roots:
        return []
    where, args = _flat_where(flt, roots)
    return conn.execute(
        f"SELECT {FILE_COLUMNS}, f.dev, f.inode, r.share, r.id AS root_id, sj.taken_at AS json_taken {BROWSE_JOINS} "
        "LEFT JOIN sidecars sc ON sc.file_id = f.id LEFT JOIN sidecar_json sj ON sj.file_id = sc.json_file_id "
        f"WHERE {' AND '.join(where)} ORDER BY f.dir, f.name" + (f" LIMIT {int(limit)}" if limit else ""),
        args).fetchall()


def _child_dirs(conn: sqlite3.Connection, root_id: int, prefix: str) -> set[str]:
    """The folder names right below ``prefix`` ('' or 'a/b/') in one root.

    It hops from one child folder to the next along the files index, so it
    costs a few lookups per child folder however many files lie below them.
    (Reading every file of a share to list its top folders took seconds on a
    big array, and longer while a scan was writing.) Text sorts bytewise:
    everything inside ``child/`` lies between ``child/`` and ``child0``, while
    names such as ``child b`` sort between ``child`` and ``child/``."""
    upper = prefix[:-1] + "0" if prefix else None   # just past every 'prefix...' (the '/' + 1 trick)
    sql = ("SELECT dir FROM files WHERE root_id = ? AND dir > ? {lt} AND state = 'present' AND container_id = 0 "
           "ORDER BY dir LIMIT 1")

    def first_after(low: str, high: str | None, inclusive: bool = False) -> str | None:
        q = sql.replace("dir > ?", "dir >= ?") if inclusive else sql
        q = q.format(lt="AND dir < ?" if high is not None else "")
        row = conn.execute(q, (root_id, low) + ((high,) if high is not None else ())).fetchone()
        return row[0] if row else None

    out: set[str] = set()
    d = first_after(prefix, upper, inclusive=bool(prefix))
    while d is not None:
        if d == prefix[:-1] or not d.startswith(prefix):  # the folder itself
            d = first_after(d, upper)
            continue
        child = d[len(prefix):].split("/", 1)[0]
        out.add(child)
        here = prefix + child
        # Inside child/: hop past all of it. Else the next folder, which may be a
        # sibling such as "child b" (and child/... comes after it, hopped then).
        d = first_after(here + "0", upper, inclusive=True) if d != here else first_after(d, upper)
    return out


_CHILD_DIRS: OrderedDict[tuple, tuple[tuple, float, frozenset[str]]] = OrderedDict()
_CHILD_DIRS_LOCK = threading.Lock()
CHILD_DIRS_KEEP = 256
CHILD_DIRS_SECONDS = 300.0


def child_dirs(conn: sqlite3.Connection, root_id: int, prefix: str) -> set[str]:
    """:func:`_child_dirs`, kept in memory until a job starts or ends (only jobs
    add, move or remove files), and for five minutes at most while one runs.

    A folder with thousands of subfolders costs thousands of index lookups.
    With the index on an array disk that a scan keeps busy, each lookup waits
    for the disk, so opening the same folder again, or from a second browser,
    took as long as the first time."""
    db_file = conn.execute("PRAGMA database_list").fetchone()[2]
    top, finished, running = conn.execute(
        "SELECT MAX(id), MAX(finished_at), COALESCE(SUM(state = 'running'), 0) FROM jobs").fetchone()
    key, version, now = (db_file, root_id, prefix), (top, finished), time.monotonic()
    with _CHILD_DIRS_LOCK:
        hit = _CHILD_DIRS.get(key)
        if hit and hit[0] == version and not (running and now - hit[1] > CHILD_DIRS_SECONDS):
            _CHILD_DIRS.move_to_end(key)
            return set(hit[2])
    names = _child_dirs(conn, root_id, prefix)
    with _CHILD_DIRS_LOCK:
        _CHILD_DIRS[key] = (version, now, frozenset(names))
        _CHILD_DIRS.move_to_end(key)
        while len(_CHILD_DIRS) > CHILD_DIRS_KEEP:
            _CHILD_DIRS.popitem(last=False)
    return names


Cursor = tuple[str, str, int]   # (dir, name, root id) of the last file shown


def _place(flt: BrowseFilter) -> tuple[list[str], list]:
    """Where the files come from: the folder itself, or with a filter the
    folder and everything below it."""
    if not flt.flat:
        return ["f.dir = ?"], [flt.dir]
    sub, sargs = _subtree(flt.dir, by_name=bool(flt.q))
    w, a = _filters(flt)
    return [sub] + w, sargs + a


def _by_date(flt: BrowseFilter) -> bool:
    return bool(flt.year or flt.camera)


# Found live (2026-12-07, Browse "still unresponsive"): a year filter walked
# every file of the share and looked up its photo details, to sort them all by
# date for one page: 84 s for "2001" on a cold array disk (1.9M files). The
# photo details are now read in date order from an index (media_taken, or
# media_camera with a camera) and the walk stops once the page is full.
DATE_FROM = ("FROM media md CROSS JOIN files f ON f.id = md.file_id LEFT JOIN av ON av.file_id = f.id")


def _date_walk(flt: BrowseFilter) -> tuple[str, str, list, str]:
    """FROM, extra conditions and ORDER BY of a listing sorted by date: one
    range of an index of the photo details, in the order it is shown (photos
    without a date last, then by file id)."""
    if flt.camera:
        # media_camera is (camera, taken_at IS NULL, taken_at): the same order.
        return DATE_FROM, "", [], "md.taken_at IS NULL, md.taken_at, md.file_id"
    # A year: photos with a date only, so taken_at alone gives the order.
    return DATE_FROM, " AND md.taken_at >= ? AND md.taken_at < ?", \
        [flt.year, _next_text(flt.year)], "md.taken_at, md.file_id"


def _next_text(s: str) -> str:
    """The first text after every text that starts with ``s``."""
    return s[:-1] + chr(ord(s[-1]) + 1) if s else "\uffff"


def browse(conn: sqlite3.Connection, flt: BrowseFilter, after: Cursor | None = None, skip: int = 0) -> dict:
    """One page of a folder (or of a search below it), fetched a page at a time.

    Files come in folder and name order, ``per_page`` at a time from where the
    last page ended (``after``), never by counting pages from the start: each
    disk of a share reads its next few rows along the (root_id, dir, name)
    index and the pages merge here, so the first page of a million-file share
    costs as much as the first page of a small one. ``next`` holds the query
    values of the following page, or None on the last one. Sorting by date
    (a year or camera filter; photos taken the same second in index order)
    has no such index, so it skips ``skip`` rows."""
    roots, base = loc_roots(conn, flt.loc)
    if not roots:
        return {"subdirs": [], "files": [], "base": "", "next": None}
    subdirs: list[str] = []
    if not flt.flat and after is None and not skip:
        prefix = flt.dir + "/" if flt.dir else ""
        names: set[str] = set()
        for rid in roots:
            names |= child_dirs(conn, rid, prefix)
        subdirs = sorted(names, key=str.lower)
    place, pargs = _place(flt)
    per = flt.per_page
    if _by_date(flt):
        rmarks = ",".join("?" * len(roots))
        w = " AND ".join([f"f.root_id IN ({rmarks})", LOOSE] + place)
        # First the page's file ids, from the indexes alone where they can
        # (files_root_state holds a file's disk, state and id), then the rows
        # of just those files. Sorting the full rows read every file of the
        # share from the disk: minutes from a cold array disk for one page.
        frm, dw, da, order = _date_walk(flt)
        ids = [r[0] for r in conn.execute(  # SC5: constants and ? marks only
            f"SELECT f.id {frm} WHERE {w}{dw} ORDER BY {order} LIMIT ? OFFSET ?",
            roots + pargs + da + [per + 1, max(skip, 0)])]
        nxt = {"skip": skip + per} if len(ids) > per else None
        ids = ids[:per]
        found = {r["id"]: r for r in conn.execute(  # SC5: constants and ? marks only
            f"SELECT {FILE_COLUMNS}, f.root_id {BROWSE_JOINS} WHERE f.id IN ({','.join('?' * len(ids))})",
            ids)} if ids else {}
        rows = [found[i] for i in ids if i in found]
    else:
        rows = []
        for rid in roots:
            w, a = ["f.root_id = ?", LOOSE] + place, [rid] + pargs
            if after is not None:
                # A file at the same path on a later disk still comes after the cursor.
                w.append("(f.dir, f.name) >= (?, ?)" if rid > after[2] else "(f.dir, f.name) > (?, ?)")
                a += [after[0], after[1]]
            rows += conn.execute(  # SC5: constants and ? marks only
                f"SELECT {FILE_COLUMNS}, f.root_id {BROWSE_JOINS} WHERE {' AND '.join(w)} "
                "ORDER BY f.dir, f.name LIMIT ?", a + [per + 1]).fetchall()
        rows.sort(key=lambda r: (r["dir"], r["name"], r["root_id"]))  # bytewise, like SQLite's text order
        nxt = None
        if len(rows) > per:
            rows = rows[:per]
            last = rows[-1]
            nxt = {"after_dir": last["dir"], "after_name": last["name"], "after_root": last["root_id"]}
    return {"subdirs": subdirs, "files": [_file_view(r) for r in rows], "base": base, "next": nxt}


COUNT_CAP = 100_000


def browse_count(conn: sqlite3.Connection, flt: BrowseFilter, cap: int = COUNT_CAP) -> tuple[int, bool]:
    """How many files the folder or search holds, counting at most ``cap``
    (True when there are more). Browse asks for it after the page is shown."""
    roots, _ = loc_roots(conn, flt.loc)
    if not roots:
        return 0, False
    place, pargs = _place(flt)
    rmarks = ",".join("?" * len(roots))
    w = " AND ".join([f"f.root_id IN ({rmarks})", LOOSE] + place)
    frm, dw, da = BROWSE_JOINS, "", []
    if _by_date(flt):
        frm, dw, da, _order = _date_walk(flt)
    n = conn.execute(f"SELECT COUNT(*) FROM (SELECT 1 {frm} WHERE {w}{dw} LIMIT ?)",  # SC5: constants
                     roots + pargs + da + [cap + 1]).fetchone()[0]
    return min(n, cap), n > cap


def _file_view(r: sqlite3.Row) -> dict:
    rel = rel_path(r)
    return {
        "id": r["id"], "name": r["name"], "dir": r["dir"], "size": r["size"], "mtime": r["mtime_ns"] / 1e9,
        "disk": r["disk"], "user_path": f"{r['user_path']}/{rel}", "path": f"{r['root_path']}/{rel}",
        "thumb": can_thumb(r), "container_id": r["container_id"], "taken_at": r["taken_at"], "camera": r["camera"],
        "dims": f"{r['width']}×{r['height']}" if r["width"] and r["height"] else None,
        "duration": r["duration"], "length": fmt_duration(r["duration"]), "gps": r["gps_lat"] is not None,
        "in_group": bool(r["in_group"]), "artist": r["artist"], "album": r["album"], "title": r["title"],
        "track": r["track"], "codecs": " + ".join(c for c in (r["vcodec"], r["acodec"]) if c) or None,
        "av_kind": r["av_kind"], "playable": r["container_id"] == 0 and category(r["ext"]) in ("audio", "video"),
        "video": r["ext"] in VIDEO_EXTS,
        "plays": r["container_id"] == 0 and plays_in_browser(r["ext"], r["vcodec"]),
    }


def facets(conn: sqlite3.Connection) -> dict:
    """The choices of Browse's filter lists (years, cameras, artists, codecs).

    Each list reads a whole table: about two seconds on a 2M-file index in
    memory, two minutes and more from a cold array disk. So a job works them
    out at its end with the other page totals (totals.py) and Browse only
    reads the saved lists. (Found live: Browse worked them out again after
    every restart, every scan, and every five minutes while a scan ran, and
    the page's other reads waited behind them for the disk.)"""
    years = [r[0] for r in conn.execute(
        "SELECT DISTINCT substr(taken_at, 1, 4) FROM media WHERE taken_at IS NOT NULL ORDER BY 1 DESC")]
    cameras = [r[0] for r in conn.execute(
        "SELECT camera FROM media WHERE camera IS NOT NULL GROUP BY camera ORDER BY COUNT(*) DESC LIMIT 200")]
    artists = [r[0] for r in conn.execute(
        "SELECT COALESCE(album_artist, artist) AS a FROM av WHERE a IS NOT NULL GROUP BY a ORDER BY a COLLATE NOCASE "
        "LIMIT 500")]
    codecs = [r[0] for r in conn.execute(
        "SELECT c FROM (SELECT vcodec AS c FROM av UNION ALL SELECT acodec FROM av) WHERE c IS NOT NULL "
        "GROUP BY c ORDER BY COUNT(*) DESC LIMIT 50")]
    return {"years": years, "cameras": cameras, "artists": artists, "codecs": codecs}


def file_detail(conn: sqlite3.Connection, file_id: int) -> dict | None:
    r = conn.execute(
        f"SELECT {FILE_COLUMNS}, f.inode, f.nlink, f.error, md.mime, md.orientation "
        f"{BROWSE_JOINS} WHERE f.id = ?",
        (file_id,),
    ).fetchone()
    if r is None:
        return None
    v = _file_view(r)
    a = conn.execute("SELECT * FROM av WHERE file_id = ?", (file_id,)).fetchone()
    v["av"] = dict(a) if a else None
    if a:
        v["av"]["container_label"] = container_label(a["container"], r["ext"])
    v.update({"inode": r["inode"], "nlink": r["nlink"], "error": r["error"], "mime": r["mime"],
              "orientation": r["orientation"], "gps_lat": r["gps_lat"], "gps_lon": r["gps_lon"]})
    v["hashes"] = {h["kind"]: (h["value"].hex() if h["kind"] not in ("img_none", "sim_none", "json_none", "stream_none") else h["value"].decode(errors="replace"))
                   for h in conn.execute("SELECT kind, value FROM hashes WHERE file_id = ?", (file_id,))}
    v["groups"] = [dict(g) for g in conn.execute(
        "SELECT g.id, g.method, g.copies, g.wasted FROM group_members m JOIN groups g ON g.id = m.group_id "
        "WHERE m.file_id = ?", (file_id,))]
    # Archive context: the archive a member lives in, or what an archive holds.
    v["container"] = None
    if r["container_id"]:
        top = conn.execute("SELECT id, container_id FROM files WHERE id = ?", (r["container_id"],)).fetchone()
        top_id = top["container_id"] or top["id"]
        v["container"] = {"id": r["container_id"], "top_id": top_id,
                          "path": f"{r['user_path']}/{_join(r['c1_dir'], r['c1_name'])}"}
    a = conn.execute("SELECT * FROM archives WHERE file_id = ?", (file_id,)).fetchone()
    v["archive"] = dict(a) if a else None
    sc = conn.execute(
        "SELECT j.*, s.json_file_id FROM sidecars s JOIN sidecar_json j ON j.file_id = s.json_file_id "
        "WHERE s.file_id = ?", (file_id,)).fetchone()
    v["sidecar"] = dict(sc) if sc else None
    return v


# -- archives -------------------------------------------------------------------

STATUSES = {"exact": "Already on disk", "image": "Same photo on disk", "similar": "Similar photo on disk",
            "archive": "Only in another archive",
            "new": "Not on disk yet", "unreadable": "Could not be read"}


def _set_label(row) -> str:
    from .archives import takeout_part

    tp = takeout_part(row["name"])
    return row["name"][:len(tp[0])] if tp else row["name"]  # the set's name as written


def archive_list(conn: sqlite3.Connection) -> list[dict]:
    """Archives on disk, with the parts of a multi-part Takeout folded into one entry."""
    rows = conn.execute(
        """SELECT a.*, f.dir, f.name, f.size, r.disk, r.user_path
           FROM archives a CROSS JOIN files f ON f.id = a.file_id JOIN roots r ON r.id = f.root_id
           WHERE f.state = 'present' AND f.container_id = 0 AND r.enabled = 1
           ORDER BY r.user_path, f.dir, f.name"""
        # CROSS JOIN: start from the few archives. Left to itself SQLite reads
        # every file through files_size first (5 s on two million files).
    ).fetchall()
    out: dict[str, dict] = {}
    for r in rows:
        key = r["takeout_set"] or f"file:{r['file_id']}"
        e = out.get(key)
        if e is None:
            e = out[key] = {
                "id": r["file_id"], "label": _set_label(r) if r["takeout_set"] else r["name"],
                "takeout": bool(r["takeout_set"]), "kind": r["kind"], "folder": r["user_path"] + ("/" + r["dir"] if r["dir"] else ""),
                "disks": [], "parts": 0, "size": 0, "members": 0, "exact": 0, "image": 0, "archive": 0,
                "similar": 0, "new": 0, "new_bytes": 0, "errors": 0, "indexed": True,
            }
        e["parts"] += 1
        e["size"] += r["size"]
        if r["disk"] not in e["disks"]:
            e["disks"].append(r["disk"])
        for k_out, k_in in (("members", "media_members"), ("exact", "cov_exact"), ("image", "cov_image"), ("similar", "cov_similar"),
                            ("archive", "cov_archive"), ("new", "cov_new"), ("new_bytes", "new_bytes")):
            e[k_out] += r[k_in] or 0
        e["errors"] += 1 if r["error"] else 0
        e["indexed"] = e["indexed"] and r["indexed_at"] is not None
    from .archive_index import level_of

    for e in out.values():
        e["covered"] = (e["exact"] + e["image"] + e["similar"]) / e["members"] if e["members"] else 0.0
        # Rounded down, so 100% always means every file (99.6% shows as 99%).
        e["exact_pct"] = 100 * e["exact"] // e["members"] if e["members"] else 0
        e["any_pct"] = 100 * (e["exact"] + e["image"] + e["similar"]) // e["members"] if e["members"] else 0
        e["level"] = level_of(e, e["members"], e["errors"])
    return sorted(out.values(), key=lambda e: (-e["new_bytes"], e["label"].lower()))


def archive_parts(conn: sqlite3.Connection, file_id: int) -> list[sqlite3.Row]:
    a = conn.execute("SELECT takeout_set FROM archives WHERE file_id = ?", (file_id,)).fetchone()
    if a is None:
        return []
    where, arg = ("a.takeout_set = ?", a["takeout_set"]) if a["takeout_set"] else ("a.file_id = ?", file_id)
    return conn.execute(
        f"""SELECT a.*, f.dir, f.name, f.size, r.disk, r.user_path, r.path AS root_path
            FROM archives a JOIN files f ON f.id = a.file_id JOIN roots r ON r.id = f.root_id
            WHERE {where} AND f.state = 'present' ORDER BY a.part, f.name""",
        (arg,),
    ).fetchall()


def archive_members(conn: sqlite3.Connection, parts: list[sqlite3.Row], threshold: int | None = None) -> list[dict]:
    """Every member of the given archives with its status, skipping Takeout
    JSON sidecars and nested archives (their own members are listed)."""
    from .archive_index import LEAF_MEMBERS_OF_TOP, member_status_sql

    sql = member_status_sql(":top", threshold)
    out = []
    for p in parts:
        for r in conn.execute(
            f"""SELECT m.id, m.dir, m.name, m.size, m.ext, m.container_id, m.error,
                       md.taken_at, sj2.taken_at AS json_taken, c1.dir AS c1_dir, c1.name AS c1_name,
                       c2.dir AS c2_dir, c2.name AS c2_name, {sql} AS status
                FROM files m
                LEFT JOIN hashes hb ON hb.file_id = m.id AND hb.kind = 'blake3'
                LEFT JOIN hashes hi ON hi.file_id = m.id AND hi.kind = 'img_exact'
                LEFT JOIN sidecar_json sj ON sj.file_id = m.id
                LEFT JOIN media md ON md.file_id = m.id
                LEFT JOIN sidecars sc ON sc.file_id = m.id
                LEFT JOIN sidecar_json sj2 ON sj2.file_id = sc.json_file_id
                LEFT JOIN files c1 ON c1.id = m.container_id
                LEFT JOIN files c2 ON c2.id = c1.container_id
                WHERE {LEAF_MEMBERS_OF_TOP}
                  AND sj.file_id IS NULL AND NOT (m.ext = 'json' AND m.size < 65536)
                ORDER BY m.dir, m.name""",
            {"top": p["file_id"]},
        ):
            nested = r["c2_name"] is not None
            out.append({
                "id": r["id"], "dir": (_join(r["c1_dir"], r["c1_name"]) + SEP + r["dir"]) if nested else r["dir"],
                "name": r["name"], "size": r["size"], "status": r["status"], "part": p["name"],
                "taken_at": r["taken_at"] or r["json_taken"],
                "thumb": r["ext"] in THUMB_EXTS and not nested and p["kind"] == "zip",
            })
    return out


def album_of(d: str) -> str:
    """Google Takeout keeps albums at Takeout/Google Photos/<album>; elsewhere
    the folder itself is the album."""
    parts = d.split("/")
    if len(parts) >= 3 and parts[0] == "Takeout" and parts[1] == "Google Photos":
        return parts[2]
    return d or "(top folder)"


def albums(members: list[dict]) -> list[dict]:
    out: dict[str, dict] = {}
    for m in members:
        a = album_of(m["dir"])
        e = out.setdefault(a, {"name": a, "members": 0, "new_bytes": 0, **{k: 0 for k in STATUSES}})
        e["members"] += 1
        e[m["status"]] += 1
        if m["status"] in ("new", "unreadable"):
            e["new_bytes"] += m["size"]
    for e in out.values():
        e["covered"] = (e["exact"] + e["image"] + e["similar"]) / e["members"] if e["members"] else 0.0
    return sorted(out.values(), key=lambda e: (e["covered"], e["name"].lower()))


# -- similar photos: review --------------------------------------------------------


def _photo(conn: sqlite3.Connection, file_id: int) -> dict | None:
    r = conn.execute(
        f"SELECT {FILE_COLUMNS}, f.nlink, sj.taken_at AS json_taken {BROWSE_JOINS} "
        "LEFT JOIN sidecars sc ON sc.file_id = f.id LEFT JOIN sidecar_json sj ON sj.file_id = sc.json_file_id "
        "WHERE f.id = ?",
        (file_id,),
    ).fetchone()
    if r is None:
        return None
    v = _file_view(r)
    v["taken_at"] = v["taken_at"] or r["json_taken"]
    v["width"], v["height"] = r["width"], r["height"]
    v["pixels"] = (r["width"] or 0) * (r["height"] or 0)
    v["folder"] = v["user_path"].rsplit("/", 1)[0]
    return v


def _aspect(p: dict) -> float | None:
    if not (p["width"] and p["height"]):
        return None
    w, h = sorted((p["width"], p["height"]))
    return h / w


def pair_view(conn: sqlite3.Connection, pair: sqlite3.Row) -> dict | None:
    """Both photos of a similar pair, the hints that support the match, the
    fields that differ and the suggested keeper."""
    from .similar import keeper_rank

    a, b = _photo(conn, pair["a"]), _photo(conn, pair["b"])
    if a is None or b is None:
        return None
    hints = []
    if a["taken_at"] and a["taken_at"] == b["taken_at"]:
        hints.append("same date taken")
    ra, rb = _aspect(a), _aspect(b)
    if ra and rb and abs(ra - rb) / max(ra, rb) < 0.01:
        hints.append("same shape")
    if a["name"].rsplit(".", 1)[0].lower() == b["name"].rsplit(".", 1)[0].lower():
        hints.append("same name")
    differs = {k for k in ("size", "dims", "taken_at", "camera", "gps", "name", "folder") if a[k] != b[k]}
    keeper = "a" if keeper_rank(a) >= keeper_rank(b) else "b"
    kept = None
    if pair["decision"] in ("keep_a", "keep_b") and pair["keep"] is not None:
        kept = a["name"] if pair["keep"] == pair["ka"] else b["name"]
    return {"kept": kept, "a": a, "b": b, "pdist": pair["pdist"], "ddist": pair["ddist"], "hints": hints, "differs": differs,
            "keeper": keeper, "decision": pair["decision"], "decided_at": pair["decided_at"],
            "strength": "close" if pair["pdist"] <= 4 else "likely" if pair["pdist"] <= 8 else "loose"}


def similar_for_file(conn: sqlite3.Connection, file_id: int, threshold: int) -> list[dict]:
    rows = conn.execute(
        """SELECT CASE WHEN a = ? THEN b ELSE a END AS other, pdist FROM similar_pairs
           WHERE (a = ? OR b = ?) AND pdist <= ? ORDER BY pdist LIMIT 50""",
        (file_id, file_id, file_id, threshold),
    ).fetchall()
    out = []
    for r in rows:
        p = _photo(conn, r["other"])
        if p:
            p["pdist"] = r["pdist"]
            out.append(p)
    return out


# -- music (milestone 7) -------------------------------------------------------------


ARTIST = "COALESCE(av.album_artist, av.artist, '')"  # the av_artist index's expression, spelled the same
SONG = "av.kind = 'audio' AND av.error IS NULL"


def music_totals(conn: sqlite3.Connection) -> dict:
    """The artists of each folder (root) for the music view, worked out by a
    job (totals.py): {root id: {artist: [tracks, bytes, seconds, duplicates,
    {album: tracks}]}}.

    Found live (2026-12-07, Browse "still unresponsive"): the music view of a
    share counted every song on every visit, reading each song's file row
    from the disk: 400 s on a cold array disk for 460,000 songs."""
    out: dict[str, dict] = {}
    for r in conn.execute(
            f"""SELECT f.root_id, {ARTIST}, av.album, COUNT(*), SUM(f.size), SUM(av.duration),
                       SUM(EXISTS (SELECT 1 FROM group_members gm WHERE gm.file_id = f.id))
                FROM av CROSS JOIN files f ON f.id = av.file_id
                WHERE +{SONG} AND f.state = 'present' AND f.container_id = 0
                GROUP BY 1, 2, 3"""):
        # "+": the whole av table in file id order, so the files' rows (and
        # the group_members_file entries) are read in order too, nearly one
        # sweep of the disk. Through av_music they came in artist order, one
        # random read per song: 421 s cold for 460,000 songs.
        a = out.setdefault(str(r[0]), {}).setdefault(r[1], [0, 0, 0, 0, {}])
        a[0] += r[3]
        a[1] += r[4] or 0
        a[2] += r[5] or 0
        a[3] += r[6] or 0
        if r[2]:
            a[4][r[2]] = a[4].get(r[2], 0) + r[3]
    return out


def _artists_of(saved: dict, roots: list[int]) -> list[dict]:
    """The artists of these folders, from the saved music totals."""
    agg: dict[str, list] = {}
    for rid in roots:
        for name, (tracks, size, seconds, dups, albums) in (saved.get(str(rid)) or {}).items():
            a = agg.setdefault(name, [0, 0, 0, 0, set()])
            a[0] += tracks
            a[1] += size
            a[2] += seconds
            a[3] += dups
            a[4].update(al for al, n in albums.items() if n > 0)
    rows = [{"name": n, "tracks": a[0], "albums": len(a[4]), "bytes": a[1], "seconds": a[2], "dups": a[3]}
            for n, a in agg.items() if a[0] > 0]
    return sorted(rows, key=lambda r: (r["name"] == "", r["name"].lower()))


def music(conn: sqlite3.Connection, flt: BrowseFilter, saved: dict | None = None) -> dict:
    """The music view of a folder and everything below it: artists, or the
    albums and tracks of one artist. At the top of a share or disk the
    artists come from ``saved`` (music_totals, saved by the last job; None:
    not saved yet, ``pending``); in a folder they are counted from the
    folder's part of the files index."""
    roots, base = loc_roots(conn, flt.loc)
    if not roots:
        return {"artists": [], "albums": [], "base": ""}
    sub, sargs = _subtree(flt.dir)
    rmarks = ",".join("?" * len(roots))
    where = f"f.root_id IN ({rmarks}) AND {LOOSE} AND {sub} AND {SONG}"
    args = roots + sargs
    if not flt.artist:
        if not flt.dir:
            if saved is None:
                return {"artists": [], "albums": [], "base": base, "pending": True}
            return {"artists": _artists_of(saved, roots), "albums": [], "base": base}
        artists = conn.execute(
            f"""SELECT {ARTIST} AS name, COUNT(*) AS tracks,
                       COUNT(DISTINCT av.album) AS albums, SUM(f.size) AS bytes, SUM(av.duration) AS seconds,
                       SUM(EXISTS (SELECT 1 FROM group_members gm WHERE gm.file_id = f.id)) AS dups
                FROM files f JOIN av ON av.file_id = f.id WHERE {where}
                GROUP BY {ARTIST}
                ORDER BY {ARTIST} = '', {ARTIST} COLLATE NOCASE""",
            # Spelled out: "GROUP BY name" meant files.name, one artist per song.
            args).fetchall()
        return {"artists": [dict(r) for r in artists], "albums": [], "base": base}
    # One artist: their songs through av_artist, then those files' rows only.
    rows = conn.execute(
        f"SELECT {FILE_COLUMNS}, av.disc, av.year, av.album_artist FROM av CROSS JOIN files f ON f.id = av.file_id "
        "JOIN roots r ON r.id = f.root_id LEFT JOIN media md ON md.file_id = f.id " + CONTAINER_JOINS + " "
        f"WHERE {where} AND {ARTIST} = ? "
        "ORDER BY av.album IS NULL, av.album COLLATE NOCASE, av.disc, av.track, f.name LIMIT 5000",
        args + [flt.artist if flt.artist != "(no artist)" else ""]).fetchall()
    albums: dict[str, dict] = {}
    for r in rows:
        a = albums.setdefault(r["album"] or "", {"name": r["album"] or "", "year": r["year"], "tracks": []})
        a["year"] = a["year"] or r["year"]
        a["tracks"].append(_file_view(r))
    return {"artists": [], "albums": list(albums.values()), "base": base}


# -- re-encoded songs and videos: review (milestone 8) ------------------------------------


def _recording(conn: sqlite3.Connection, file_id: int) -> dict | None:
    r = conn.execute(
        f"SELECT {FILE_COLUMNS}, av.kind, av.container, av.bitrate, av.channels, av.sample_rate, av.fps, "
        f"av.tags AS tag_count, av.duration AS seconds {BROWSE_JOINS} WHERE f.id = ?",
        (file_id,),
    ).fetchone()
    if r is None or r["kind"] is None:
        return None
    v = _file_view(r)
    v.update(kind=r["kind"], ext=r["ext"], vcodec=r["vcodec"], acodec=r["acodec"], width=r["width"], height=r["height"],
             bitrate=r["bitrate"], seconds=r["seconds"], tag_count=r["tag_count"] or 0,
             folder=v["user_path"].rsplit("/", 1)[0],
             container=container_label(r["container"], r["ext"]),
             kbps=f"{r['bitrate'] // 1000:,} kb/s" if r["bitrate"] else None,
             audio=", ".join(x for x in (
                 f"{r['sample_rate'] / 1000:g} kHz" if r["sample_rate"] else "",
                 {1: "mono", 2: "stereo"}.get(r["channels"], f"{r['channels']} channels" if r["channels"] else ""))
                 if x) or None,
             fps=f"{r['fps']:g} fps" if r["fps"] else None)
    return v


def media_pair_view(conn: sqlite3.Connection, pair: sqlite3.Row) -> dict | None:
    """Both copies of a re-encoded pair, the fields that differ and the suggested keeper."""
    from .media_similar import keeper_rank, other_version

    a, b = _recording(conn, pair["a"]), _recording(conn, pair["b"])
    if a is None or b is None:
        return None
    differs = {k for k in ("size", "length", "codecs", "kbps", "dims", "audio", "fps", "container", "title",
                           "artist", "album", "name", "folder") if a[k] != b[k]}
    hints = []
    if a["name"].rsplit(".", 1)[0].lower() == b["name"].rsplit(".", 1)[0].lower():
        hints.append("same name")
    if a["title"] and a["title"] == b["title"]:
        hints.append("same title")
    version = other_version(pair["kind"], a["seconds"], b["seconds"], pair["offset"])
    if version and a["seconds"] and b["seconds"] and abs(a["seconds"] - b["seconds"]) > 1:
        hints.append(f"{fmt_duration(abs(a['seconds'] - b['seconds']))} longer on the "
                     f"{'left' if a['seconds'] > b['seconds'] else 'right'}")
    if pair["offset"]:
        hints.append(f"starts {abs(pair['offset']):g} s apart")
    keeper = "a" if keeper_rank(a) >= keeper_rank(b) else "b"
    frees = (b if keeper == "a" else a)["size"]  # pairs are never one file twice (media_similar._same)
    kept = None
    if pair["decision"] in ("keep_a", "keep_b") and pair["keep"] is not None:
        kept = a["name"] if pair["keep"] == pair["ka"] else b["name"]
    score = round(100 * pair["score"])
    return {"a": a, "b": b, "kind": pair["kind"], "score": score, "offset": pair["offset"], "hints": hints,
            "differs": differs, "keeper": keeper, "kept": kept, "version": version, "frees": frees,
            "decision": pair["decision"], "decided_at": pair["decided_at"],
            "strength": "close" if score >= 95 else "likely" if score >= (90 if pair["kind"] == "audio" else 75)
            else "loose"}


def takeout_found(conn: sqlite3.Connection) -> dict | None:
    """Google Takeout downloads the archive scanner found and opened, for the
    Setup card. The archives table holds one row per opened archive (a few
    thousand at most), so this is cheap enough for a page, as long as SQLite
    starts from it: with a plain JOIN and no ANALYZE it walked every present
    file through files_size and looked each one up in archives, which made the
    Setup page wait seconds on a 1.9M-file index on the array. CROSS JOIN keeps
    archives first (takeout_set index, then one files lookup per archive)."""
    r = conn.execute("SELECT COUNT(DISTINCT a.takeout_set) AS sets, COUNT(*) AS files FROM archives a "
                     "CROSS JOIN files f ON f.id = a.file_id "
                     "WHERE a.takeout_set IS NOT NULL AND f.state = 'present'").fetchone()
    return {"sets": r["sets"], "files": r["files"]} if r and r["files"] else None
