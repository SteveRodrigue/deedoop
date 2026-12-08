"""Similar photos: perceptual hashes, candidate pairs and review decisions.

Two photos are *similar* when they look the same but their image data
differs: a recompressed copy (Google Photos "Storage saver"), a resized
export, a copy saved by an editor. Each photo gets two 64-bit perceptual
hashes, computed on a small greyscale version with its EXIF rotation
applied:

* pHash: the 8x8 lowest frequencies of a 32x32 DCT, each bit telling
  whether the coefficient is above the median.
* dHash: each bit telling whether a pixel of a 9x8 version is brighter than
  its right-hand neighbour.

Pairs whose pHash differ in at most ``MAX_DISTANCE`` bits are stored; the
threshold set in the app (default 8) decides which of them are shown. Pairs
are found with multi-index hashing: the 64 bits are split into four 16-bit
parts, and two hashes within distance 10 must agree on at least one part up
to 2 bits, so only those buckets are compared (roughly one to two minutes per
million photos).

Similar matches are suggestions. They go to the review queue, and nothing
is counted as reclaimable until a person has looked at them. A decision is
stored against the two photos' image-data hashes, so it survives rescans,
renames and moves, and a pair marked "not the same photo" never comes back.
"""

from __future__ import annotations

import io
import itertools
import sqlite3
import time
from collections import defaultdict
from collections.abc import Callable

import numpy as np

from . import db, review_sort
from .imaging import upright

try:
    from PIL import Image
except ImportError:  # pragma: no cover
    Image = None

# Largest distance stored; the threshold slider goes up to here.
MAX_DISTANCE = 10
DEFAULT_THRESHOLD = 8
_PARTS = 4
_PART_RADIUS = MAX_DISTANCE // _PARTS  # 2: by pigeonhole, one part is this close
# Near-uniform images (black frames, blank scans) all hash alike; skip them.
_MIN_BITS, _MAX_BITS = 4, 60
# A bucket this full is a degenerate hash shared by many unrelated images.
_MAX_BUCKET = 400

DECISIONS = {
    "keep_a": "Same photo, keep left",
    "keep_b": "Same photo, keep right",
    "both": "Same photo, keep both",
    "remove_both": "Remove both photos",
    "not_dup": "Not the same photo",
    "later": "Decide later",
}
# Decisions that take a pair out of the similar groups.
_UNLINKED = ("both", "not_dup")


# -- perceptual hashes ---------------------------------------------------------------


def _dct_matrix(n: int) -> np.ndarray:
    k = np.arange(n)[:, None]
    i = np.arange(n)[None, :]
    m = np.cos(np.pi * (2 * i + 1) * k / (2 * n)) * np.sqrt(2 / n)
    m[0] /= np.sqrt(2)
    return m


_DCT32 = _dct_matrix(32)


def _pack(bits: np.ndarray) -> bytes:
    return np.packbits(bits.astype(np.uint8)).tobytes()


def hashes_from_image(im) -> dict[str, bytes]:
    """pHash and dHash of an opened Pillow image."""
    if getattr(im, "format", None) == "JPEG":
        im.draft("L", (256, 256))  # decode at a fraction of the size: much faster
    im = upright(im)
    if im.mode not in ("L", "RGB"):
        im = im.convert("RGBA").convert("RGB") if "A" in im.mode or im.mode == "P" else im.convert("RGB")
    g = im.convert("L")
    g.thumbnail((256, 256), Image.Resampling.BILINEAR)
    a = np.asarray(g.resize((32, 32), Image.Resampling.LANCZOS), dtype=np.float64)
    low = (_DCT32 @ a @ _DCT32.T)[:8, :8].flatten()
    p = low > np.median(low[1:])  # the DC term would skew the median
    s = np.asarray(g.resize((9, 8), Image.Resampling.LANCZOS), dtype=np.int16)
    d = (s[:, 1:] > s[:, :-1]).flatten()
    return {"phash": _pack(p), "dhash": _pack(d)}


def similar_hashes(data: bytes) -> dict[str, bytes]:
    """pHash and dHash of an encoded image, or ``sim_none`` with the reason."""
    if Image is None:  # pragma: no cover
        return {"sim_none": b"Pillow is not installed"}
    try:
        with Image.open(io.BytesIO(data)) as im:
            return hashes_from_image(im)
    except (OSError, SyntaxError, ValueError, Image.DecompressionBombError) as e:
        return {"sim_none": f"cannot decode: {e}".encode()[:300]}
    except Exception as e:  # noqa: BLE001 - a photo Pillow chokes on must not stop a scan or lose its archive
        return {"sim_none": f"cannot decode: {type(e).__name__}: {e}".encode()[:300]}


def distance(a: bytes, b: bytes) -> int:
    return (int.from_bytes(a, "big") ^ int.from_bytes(b, "big")).bit_count()


# -- candidate pairs -----------------------------------------------------------------


def _popcount64(x: np.ndarray) -> np.ndarray:
    x = x - ((x >> np.uint64(1)) & np.uint64(0x5555555555555555))
    x = (x & np.uint64(0x3333333333333333)) + ((x >> np.uint64(2)) & np.uint64(0x3333333333333333))
    x = (x + (x >> np.uint64(4))) & np.uint64(0x0F0F0F0F0F0F0F0F)
    return ((x * np.uint64(0x0101010101010101)) >> np.uint64(56)).astype(np.int64)


def _masks16(radius: int) -> list[int]:
    out = [0]
    for r in range(1, radius + 1):
        for bits in itertools.combinations(range(16), r):
            out.append(sum(1 << b for b in bits))
    return out


def near_pairs(hashes: np.ndarray, max_distance: int = MAX_DISTANCE,
               on_round: Callable[[int, int], None] | None = None) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """All index pairs ``i < j`` with Hamming distance at most ``max_distance``.

    ``hashes`` is a uint64 array. Returns (i, j, distance).
    """
    n = len(hashes)
    if n < 2:
        empty = np.empty(0, dtype=np.int64)
        return empty, empty, empty
    radius = max_distance // _PARTS
    masks = _masks16(radius)
    found_i, found_j = [], []
    rounds, done = _PARTS * len(masks), 0
    for part in range(_PARTS):
        seg = ((hashes >> np.uint64(16 * part)) & np.uint64(0xFFFF)).astype(np.int64)
        order = np.argsort(seg, kind="stable")
        # 16-bit buckets: where each value starts in ``order`` and how many share it
        bucket_n = np.bincount(seg, minlength=1 << 16)
        bucket_start = np.cumsum(bucket_n) - bucket_n
        bucket_n[bucket_n > _MAX_BUCKET] = 0
        for m in masks:
            done += 1
            if on_round:
                on_round(done, rounds)
            keys = seg ^ m
            left = bucket_start[keys]
            counts = bucket_n[keys]
            total = int(counts.sum())
            if total == 0:
                continue
            qi = np.repeat(np.arange(n), counts)
            # position inside each run: 0..count-1
            starts = np.repeat(left, counts)
            offs = np.arange(total) - np.repeat(np.cumsum(counts) - counts, counts)
            qj = order[starts + offs]
            keep = qi < qj
            qi, qj = qi[keep], qj[keep]
            if len(qi) == 0:
                continue
            d = _popcount64(hashes[qi] ^ hashes[qj])
            ok = d <= max_distance
            found_i.append(qi[ok])
            found_j.append(qj[ok])
    if not found_i:
        empty = np.empty(0, dtype=np.int64)
        return empty, empty, empty
    pi = np.concatenate(found_i)
    pj = np.concatenate(found_j)
    uniq = np.unique(pi * n + pj)
    pi, pj = uniq // n, uniq % n
    return pi, pj, _popcount64(hashes[pi] ^ hashes[pj])


def rebuild_pairs(conn: sqlite3.Connection, progress: Callable[..., None] | None = None) -> int:
    """Recompute ``similar_pairs`` from the stored perceptual hashes.

    Pairs between two loose photos go to the review queue; pairs between a
    loose photo and an archive member feed the archive coverage report.
    Copies with the same image data are already exact or same-photo
    duplicates and are left out. ``progress(step=, done=, todo=, unit=)``
    hears how far it is, for the scan's status.
    """
    say = progress or (lambda **kw: None)
    say(step="loading the photos' fingerprints")
    rows = conn.execute(
        """SELECT f.id, f.container_id, f.dev, f.inode, p.value AS ph, d.value AS dh,
                  COALESCE(ie.value, b3.value) AS ident
           FROM files f JOIN roots r ON r.id = f.root_id
           JOIN hashes p ON p.file_id = f.id AND p.kind = 'phash'
           JOIN hashes d ON d.file_id = f.id AND d.kind = 'dhash'
           LEFT JOIN hashes ie ON ie.file_id = f.id AND ie.kind = 'img_exact'
           LEFT JOIN hashes b3 ON b3.file_id = f.id AND b3.kind = 'blake3'
           WHERE f.state = 'present' AND r.enabled = 1"""
    ).fetchall()
    ids, loose, phys, ph, dh, ident = [], [], [], [], [], []
    for r in rows:
        v = int.from_bytes(r["ph"], "big")
        if not _MIN_BITS <= v.bit_count() <= _MAX_BITS:
            continue
        ids.append(r["id"])
        loose.append(r["container_id"] == 0)
        phys.append((r["dev"], r["inode"]) if r["container_id"] == 0 else ("m", r["id"]))
        ph.append(v)
        dh.append(int.from_bytes(r["dh"], "big"))
        ident.append(r["ident"])
    hashes = np.array(ph, dtype=np.uint64)
    say(step=f"comparing {len(ids):,} photos", unit="steps", done=0, todo=1)
    pi, pj, pd = near_pairs(hashes, on_round=lambda done, todo: say(done=done, todo=todo))
    say(step="saving the pairs to review", todo=0, done=0)
    out = []
    for i, j, d in zip(pi.tolist(), pj.tolist(), pd.tolist(), strict=True):
        if not (loose[i] or loose[j]):
            continue  # two archive members: not actionable, and Takeouts repeat a lot
        if phys[i] == phys[j] or (ident[i] is not None and ident[i] == ident[j]):
            continue
        a, b = (ids[i], ids[j]) if ids[i] < ids[j] else (ids[j], ids[i])
        out.append((a, b, d, (dh[i] ^ dh[j]).bit_count()))
    with db.Tx(conn):  # only the pairs that came or went are written (db.write_pairs)
        db.write_pairs(conn, "similar_pairs", out, ("a", "b", "pdist", "ddist"))
    return len(out)


# -- decisions and groups --------------------------------------------------------------

# The identity a decision is stored against: the image data, so a renamed or
# moved photo keeps its verdict.
IDENT = "(SELECT COALESCE(MAX(CASE WHEN kind = 'img_exact' THEN value END), MAX(CASE WHEN kind = 'blake3' THEN value END)) FROM hashes WHERE file_id = {f} AND kind IN ('img_exact', 'blake3'))"


def pair_key(conn: sqlite3.Connection, a: int, b: int) -> tuple[bytes, bytes] | None:
    ka = conn.execute("SELECT " + IDENT.format(f="?"), (a,)).fetchone()[0]
    kb = conn.execute("SELECT " + IDENT.format(f="?"), (b,)).fetchone()[0]
    if ka is None or kb is None:
        return None
    return (ka, kb) if ka <= kb else (kb, ka)


# The loose files whose identity is ``key``: by image data, or by content for a
# file that has no image hash. Read from hashes_kind_value, so the cost follows
# the copies of one picture, never the whole index.
FILES_WITH_IDENT = """
    SELECT h.file_id FROM hashes h WHERE h.kind = 'img_exact' AND h.value = :k
    UNION
    SELECT h.file_id FROM hashes h WHERE h.kind = 'blake3' AND h.value = :k
       AND NOT EXISTS (SELECT 1 FROM hashes x WHERE x.file_id = h.file_id AND x.kind = 'img_exact')
"""


def pairs_of_keys(conn: sqlite3.Connection, pairs: str, files_with_key: str, key_a: bytes, key_b: bytes,
                  files_where: str, pair_where: str = "", params: dict | None = None) -> list[tuple[int, int, bytes, bytes]]:
    """The pairs (a, b, key of a, key of b) between the copies of two keys:
    what one decision covers. Reads the copies of these two files and their
    pairs only, never the whole pair table."""
    key_of: dict[int, bytes] = {}
    for k in (key_a, key_b):
        for r in conn.execute(f"SELECT f.id FROM ({files_with_key}) k CROSS JOIN files f ON f.id = k.file_id "
                              f"WHERE {files_where}", {"k": k}):
            key_of[r[0]] = k
    side_a = [f for f, k in key_of.items() if k == key_a]
    side_b = [f for f, k in key_of.items() if k == key_b]
    found: set[tuple[int, int]] = set()
    for x in side_a:
        for y in side_b:
            if x == y:
                continue
            for a, b in ((x, y), (y, x)):
                if conn.execute(f"SELECT 1 FROM {pairs} p WHERE p.a = :a AND p.b = :b {pair_where}",
                                {"a": a, "b": b, **(params or {})}).fetchone():
                    found.add((a, b))
    return [(a, b, key_of[a], key_of[b]) for a, b in sorted(found)]


def removals_from_decisions(conn: sqlite3.Connection, reviews: str, pairs: str, files_with_key: str,
                            files_where: str, pair_where: str = "", params: dict | None = None,
                            only: tuple[bytes, bytes] | None = None) -> list[tuple[int, int | None]]:
    """(remove, keep) pairs from "Keep left" / "Keep right" decisions, and
    (remove, None) for both files of a "Remove both" decision, found from the
    decisions themselves: a few clicks' worth of rows, not every pair in the
    index (the pair tables run to millions of rows; reading them all took ten
    minutes on a cold disk). The same rows as reading every pair with its decision.
    ``only``: the one decision on these two keys (what a click changes)."""
    out: list[tuple[int, int | None]] = []
    one = " AND key_a = ? AND key_b = ?" if only else ""
    for rv in conn.execute(f"SELECT key_a, key_b, decision, keep FROM {reviews} "
                           f"WHERE decision IN ('keep_a', 'keep_b', 'remove_both'){one}", only or ()).fetchall():
        for a, b, ka, kb in pairs_of_keys(conn, pairs, files_with_key, rv["key_a"], rv["key_b"],
                                          files_where, pair_where, params):
            if rv["decision"] == "remove_both":
                out += [(a, None), (b, None)]
            elif rv["keep"] == ka and rv["keep"] != kb:
                out.append((b, a))
            elif rv["keep"] == kb and rv["keep"] != ka:
                out.append((a, b))
    return out


def decide(conn: sqlite3.Connection, a: int, b: int, decision: str) -> bool:
    """Record a decision on the pair (a, b) as shown: a on the left."""
    if decision not in DECISIONS:
        return False
    key = pair_key(conn, a, b)
    if key is None:
        return False
    keep = None
    if decision in ("keep_a", "keep_b"):
        keeper = a if decision == "keep_a" else b
        keep = conn.execute("SELECT " + IDENT.format(f="?"), (keeper,)).fetchone()[0]
    with db.Tx(conn):
        conn.execute(
            "INSERT OR REPLACE INTO reviews(key_a, key_b, decision, keep, decided_at) VALUES (?, ?, ?, ?, ?)",
            (key[0], key[1], decision, keep, time.time()),
        )
    return True


def undo(conn: sqlite3.Connection, a: int, b: int) -> None:
    key = pair_key(conn, a, b)
    if key:
        with db.Tx(conn):
            conn.execute("DELETE FROM reviews WHERE key_a = ? AND key_b = ?", key)


PAIRS_WITH_DECISION = f"""
    SELECT sp.a, sp.b, sp.pdist, sp.ddist, rv.decision, rv.decided_at, rv.keep,
           {IDENT.format(f="sp.a")} AS ka, {IDENT.format(f="sp.b")} AS kb
    FROM similar_pairs sp
    JOIN files fa ON fa.id = sp.a JOIN files fb ON fb.id = sp.b
    LEFT JOIN reviews rv
      ON rv.key_a = MIN({IDENT.format(f="sp.a")}, {IDENT.format(f="sp.b")})
     AND rv.key_b = MAX({IDENT.format(f="sp.a")}, {IDENT.format(f="sp.b")})
    WHERE sp.pdist <= :t AND fa.container_id = 0 AND fb.container_id = 0
"""


def rebuild_similar_groups(conn: sqlite3.Connection, threshold: int) -> dict:
    """Group loose photos joined by similar pairs within the threshold, leaving
    out pairs marked "not the same photo" or "keep both"."""
    edges = [r for r in conn.execute(PAIRS_WITH_DECISION, {"t": threshold})
             if r["decision"] not in _UNLINKED]
    with db.Tx(conn):
        conn.execute("DELETE FROM groups WHERE method = 'similar'")
        return _write_groups(conn, edges)


def rebuild_similar_around(conn: sqlite3.Connection, threshold: int, a: int, b: int) -> dict:
    """After a decision on the pair (a, b), or its undo: rebuild only the groups
    it can change, not every similar group (issue #78). A decision is stored
    against the two photos' image data, so it applies to every copy of either;
    the groups those copies were in, and what they link to now, are rebuilt."""
    key = pair_key(conn, a, b)
    seeds = {a, b}
    if key:
        seeds |= {r[0] for r in conn.execute(
            "SELECT h.file_id FROM hashes h JOIN files f ON f.id = h.file_id "
            "WHERE h.kind IN ('img_exact', 'blake3') AND h.value IN (?, ?) AND f.container_id = 0", key)}
    return rebuild_similar_for_files(conn, threshold, seeds)


def rebuild_similar_for_files(conn: sqlite3.Connection, threshold: int, seeds: set[int]) -> dict:
    """Rebuild only the similar groups that hold one of ``seeds`` or link to
    them now: after a Review decision (above) or a change of those files
    (changes.regroup_after_change). Rebuilding every similar group read every
    pair and its files (frugal rule, 2026-12-08)."""
    seeds = set(seeds)
    seeds |= set(_ids(conn, "SELECT gm2.file_id FROM group_members gm CROSS JOIN groups g ON g.id = gm.group_id "
                            "AND g.method = 'similar' CROSS JOIN group_members gm2 ON gm2.group_id = g.id "
                            "WHERE gm.file_id IN ({0})", seeds))
    by_a, by_b = PAIRS_WITH_DECISION + " AND sp.a = :x", PAIRS_WITH_DECISION + " AND sp.b = :x"
    nodes, todo, edges, seen = set(seeds), list(seeds), [], set()
    while todo:
        x = todo.pop()
        for q in (by_a, by_b):
            for r in conn.execute(q, {"t": threshold, "x": x}):
                if r["decision"] in _UNLINKED or (r["a"], r["b"]) in seen:
                    continue
                seen.add((r["a"], r["b"]))
                edges.append(r)
                for y in (r["a"], r["b"]):
                    if y not in nodes:
                        nodes.add(y)
                        todo.append(y)
    with db.Tx(conn):
        old = _ids(conn, "SELECT DISTINCT g.id FROM group_members gm CROSS JOIN groups g ON g.id = gm.group_id "
                         "WHERE g.method = 'similar' AND gm.file_id IN ({0})", nodes)  # files first, not every group
        for i in range(0, len(old), 500):
            chunk = old[i:i + 500]
            conn.execute(f"DELETE FROM groups WHERE id IN ({','.join('?' * len(chunk))})", chunk)  # noqa: S608 - SC5: placeholders only
        return _write_groups(conn, edges)


def _ids(conn: sqlite3.Connection, sql: str, ids) -> list[int]:
    """``sql`` over ``ids`` in chunks of placeholders (``{0}``)."""
    ids, out = list(ids), []
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        out += [r[0] for r in conn.execute(sql.format(",".join("?" * len(chunk))), chunk)]
    return out


def _write_groups(conn: sqlite3.Connection, edges: list) -> dict:
    """Insert one similar group per connected set of ``edges`` (inside a Tx)."""
    from .categories import group_category

    parent: dict[int, int] = {}

    def find(x: int) -> int:
        while parent.setdefault(x, x) != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for e in edges:
        ra, rb = find(e["a"]), find(e["b"])
        if ra != rb:
            parent[max(ra, rb)] = min(ra, rb)
    comps: dict[int, list[int]] = defaultdict(list)
    for x in list(parent):
        comps[find(x)].append(x)
    open_by_comp: dict[int, int] = defaultdict(int)
    best_by_comp: dict[int, int] = {}
    for e in edges:
        c = find(e["a"])
        if e["decision"] in (None, "later"):
            open_by_comp[c] += 1
        best_by_comp[c] = min(best_by_comp.get(c, 99), e["pdist"])
    now = time.time()
    groups = wasted = files = 0
    for root, members in comps.items():
        if len(members) < 2:
            continue
        marks = ",".join("?" * len(members))
        info = conn.execute(
            f"""SELECT f.id, f.size, f.ext, f.dev, f.inode, md.width, md.height, md.taken_at
                FROM files f LEFT JOIN media md ON md.file_id = f.id WHERE f.id IN ({marks})""",
            members,
        ).fetchall()
        phys = {(r["dev"], r["inode"]): r for r in info}
        keeper = max(info, key=keeper_rank)
        w = sum(r["size"] for r in phys.values()) - keeper["size"]
        cur = conn.execute(
            "INSERT INTO groups(method, key, size, file_count, copies, wasted, category, built_at, score, "
            "pending) VALUES ('similar', ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (f"s{root}", keeper["size"], len(info), len(phys), max(w, 0),
             group_category([r["ext"] for r in info]), now, best_by_comp.get(root, 0),
             open_by_comp.get(root, 0)),
        )
        conn.executemany("INSERT INTO group_members(group_id, file_id) VALUES (?, ?)",
                         [(cur.lastrowid, r["id"]) for r in info])
        groups += 1
        wasted += max(w, 0)
        files += len(info)
    return {"groups": groups, "wasted": wasted, "files": files}


def keeper_rank(r) -> tuple:
    """The copy to keep: highest resolution, then largest file, then the
    earliest date taken."""
    pixels = (r["width"] or 0) * (r["height"] or 0)
    taken = r["taken_at"] or "9999"
    return (pixels, r["size"], [-ord(c) for c in taken])


def queue(conn: sqlite3.Connection, threshold: int, decided: bool = False, limit: int = 200,
          sort: str = review_sort.DEFAULT) -> list[sqlite3.Row]:
    """Pairs to review (closest first, or in ``sort`` order, see review_sort),
    or the decided ones (latest first)."""
    if decided:
        sql = PAIRS_WITH_DECISION + " AND rv.decision IS NOT NULL AND rv.decision != 'later' ORDER BY rv.decided_at DESC LIMIT :n"
        return conn.execute(sql, {"t": threshold, "n": limit}).fetchall()
    # Not yet decided first, then "later", each in order. Two queries, so each
    # walks an index in order and stops after ``limit`` rows, instead of sorting
    # every pair (a second or more on a big index).
    base, order = PAIRS_WITH_DECISION, "sp.pdist, sp.ddist, sp.a, sp.b"
    chosen = review_sort.order(sort, "similar_pairs", "sp")
    if chosen:
        index, order = chosen
        base = base.replace("FROM similar_pairs sp", f"FROM similar_pairs sp INDEXED BY {index}")
    tail = f" ORDER BY {order} LIMIT :n"
    out = conn.execute(base + " AND rv.decision IS NULL" + tail, {"t": threshold, "n": limit}).fetchall()
    if len(out) < limit:
        out += conn.execute(base + " AND rv.decision = 'later'" + tail, {"t": threshold, "n": limit - len(out)}).fetchall()
    return out


def counts(conn: sqlite3.Connection, threshold: int) -> dict:
    r = conn.execute(
        f"""SELECT COUNT(*) AS pairs,
                   SUM(decision IS NULL OR decision = 'later') AS open,
                   SUM(decision = 'later') AS later
            FROM ({PAIRS_WITH_DECISION})""",
        {"t": threshold},
    ).fetchone()
    return {"pairs": r["pairs"] or 0, "open": r["open"] or 0, "later": r["later"] or 0,
            "decided": (r["pairs"] or 0) - (r["open"] or 0)}
