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
to 2 bits, so only those buckets are compared. The search runs in steps of a
fixed size and its pairs are written a range of photos at a time, so its
memory does not grow with the number of pairs (PairFinder, rebuild_pairs).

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
from array import array
from collections import defaultdict
from collections.abc import Callable, Iterable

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


# Comparisons worked out in one numpy step. Each costs about 80 bytes of
# temporary arrays, so a step stays near 20 MB whatever the number of photos.
# A user's scan #29 (2026-12-13) was killed for memory here: one step built
# arrays as long as every photo times its bucket (1.4 GB on 1.3M random
# hashes, several GB on real photos, whose hashes crowd some buckets).
CHUNK = 1 << 18
# Pairs held before they are written: the photos compared in one pass are cut
# short when their pairs pass this, and the rest wait for the next pass.
PASS_PAIRS = 1 << 20
# A range of photos that took this long gets a line in the job log.
RANGE_LOG_SECONDS = 60


class PairFinder:
    """Multi-index search for near pHashes, in bounded steps.

    The 64 bits are split into four 16-bit parts; two hashes within
    ``max_distance`` agree on at least one part up to ``max_distance // 4``
    bits, so for each part and each mask of up to that many bits a photo is
    compared with the photos whose part equals its own part XOR the mask.

    A pair ``i < j`` is found from ``i``'s side only, and only in the first
    part that finds it, so it comes out once without a set of pairs seen.
    ``run(lo, hi)`` compares the photos ``lo .. hi - 1`` with every later one.

    Memory: the hashes, and per part a 16-bit value and a 32-bit position per
    photo (~32 bytes per photo in all), 64 KiB buckets, plus one step
    (``CHUNK``)."""

    def __init__(self, hashes: np.ndarray, max_distance: int = MAX_DISTANCE):
        self.hashes = np.ascontiguousarray(hashes, dtype=np.uint64)
        self.n = n = len(self.hashes)
        self.max_distance = max_distance
        self.radius = max_distance // _PARTS
        self.masks = np.array(_masks16(self.radius), dtype=np.uint16)
        self.seg, self.order, self.start, self.count, self.open = [], [], [], [], []
        for part in range(_PARTS):
            seg = ((self.hashes >> np.uint64(16 * part)) & np.uint64(0xFFFF)).astype(np.uint16)
            order = np.argsort(seg, kind="stable").astype(np.int32 if n < 2**31 else np.int64)
            count = np.bincount(seg, minlength=1 << 16).astype(np.int64)
            start = np.cumsum(count) - count
            full = count > _MAX_BUCKET  # a degenerate hash shared by many unrelated images
            count[full] = 0
            self.seg.append(seg)
            self.order.append(order)
            self.start.append(start)
            self.count.append(count)
            self.open.append(~full)
        self.rounds = _PARTS * len(self.masks)
        self.hi_now = 0  # the end of the range being compared (it can be cut short)

    def _first_part(self, part: int, qi: np.ndarray, qj: np.ndarray) -> np.ndarray:
        """True where no earlier part already found the pair (i, j)."""
        keep = np.ones(len(qi), dtype=bool)
        for q in range(part):
            sj = self.seg[q][qj]
            close = _popcount64((self.seg[q][qi] ^ sj).astype(np.uint64)) <= self.radius
            keep &= ~(close & self.open[q][sj])
        return keep

    def run(self, lo: int, hi: int, accept: Callable[[np.ndarray, np.ndarray], np.ndarray] | None = None,
            budget: int | None = None, on_round: Callable[[int, int], None] | None = None
            ) -> tuple[int, np.ndarray, np.ndarray, np.ndarray]:
        """Pairs ``i < j`` with ``lo <= i < hi`` within the distance, that
        ``accept(i, j)`` (a boolean mask) keeps. When more than ``budget``
        pairs turn up, ``hi`` is lowered to keep about half of them, and the
        photos from the new ``hi`` on are left for the next run.
        Returns (hi, i, j, distance), sorted by (i, j)."""
        found_i: list[np.ndarray] = []
        found_j: list[np.ndarray] = []
        held, done = 0, 0
        self.hi_now = hi
        h = self.hashes
        for part in range(_PARTS):
            seg, order, start, count = self.seg[part], self.order[part], self.start[part], self.count[part]
            for m in self.masks:
                done += 1
                if on_round:
                    on_round(done, self.rounds)
                if hi <= lo:
                    continue
                keys = seg[lo:hi] ^ m
                counts = count[keys]
                ends = np.cumsum(counts)
                if ends[-1] == 0:
                    continue
                a = 0
                while a < hi - lo:
                    base = ends[a - 1] if a else 0
                    b = max(a + 1, int(np.searchsorted(ends, base + CHUNK, side="right")))
                    b = min(b, hi - lo)
                    c = counts[a:b]
                    total = int(ends[b - 1] - base)
                    if total:
                        qi = np.repeat(np.arange(lo + a, lo + b), c)
                        offs = np.arange(total) - np.repeat(ends[a:b] - c - base, c)
                        qj = order[np.repeat(start[keys[a:b]], c) + offs].astype(np.int64)
                        del offs
                        ok = qi < qj
                        qi, qj = qi[ok], qj[ok]
                        ok = _popcount64(h[qi] ^ h[qj]) <= self.max_distance
                        qi, qj = qi[ok], qj[ok]
                        if part and len(qi):
                            ok = self._first_part(part, qi, qj)
                            qi, qj = qi[ok], qj[ok]
                        if accept is not None and len(qi):
                            ok = accept(qi, qj)
                            qi, qj = qi[ok], qj[ok]
                        if len(qi):
                            found_i.append(qi)
                            found_j.append(qj)
                            held += len(qi)
                    a = b
                    if budget is not None and held > budget:
                        hi = self.hi_now = self._shrink(found_i, found_j, lo, hi)
                        held = sum(len(x) for x in found_i)
                        if b >= hi - lo:
                            break
        if found_i:
            pi, pj = np.concatenate(found_i), np.concatenate(found_j)
        else:
            pi = pj = np.empty(0, dtype=np.int64)
        srt = np.lexsort((pj, pi))
        pi, pj = pi[srt], pj[srt]
        return hi, pi, pj, _popcount64(h[pi] ^ h[pj])

    @staticmethod
    def _shrink(found_i: list, found_j: list, lo: int, hi: int) -> int:
        """Keep the pairs of the first photos, about half of those held."""
        allq = np.concatenate(found_i)
        cut = int(np.partition(allq, len(allq) // 2)[len(allq) // 2])
        cut = max(cut, lo + 1)  # one photo's pairs always fit: a pass never stalls
        if cut >= hi:
            return hi
        for k in range(len(found_i)):
            ok = found_i[k] < cut
            found_i[k], found_j[k] = found_i[k][ok], found_j[k][ok]
        return cut


def near_pairs(hashes: np.ndarray, max_distance: int = MAX_DISTANCE,
               on_round: Callable[[int, int], None] | None = None) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """All index pairs ``i < j`` with Hamming distance at most ``max_distance``.

    ``hashes`` is a uint64 array. Returns (i, j, distance). For tests and small
    sets: it holds every pair; rebuild_pairs writes them a pass at a time."""
    if len(hashes) < 2:
        empty = np.empty(0, dtype=np.int64)
        return empty, empty, empty
    finder = PairFinder(hashes, max_distance)
    _, pi, pj, pd = finder.run(0, finder.n, on_round=on_round)
    return pi, pj, pd


_LOAD_BATCH = 10_000
_WRITE_BATCH = 10_000
_TX_PAIRS = 50_000


def _load(conn: sqlite3.Connection) -> dict[str, np.ndarray]:
    """The photos' fingerprints as flat arrays sorted by file id, read in
    batches: ~65 bytes per photo (80 MB for 1.3M photos), never one Python
    object per row. ``ident`` keeps the first 8 bytes of the image-data (or
    content) hash, enough to tell two copies of the same data apart from two
    different photos; 0 means none."""
    cols = {k: array("q") for k in ("id", "dev", "ino", "loose", "ident", "size")}
    ph, dh = array("Q"), array("Q")
    cur = conn.execute(
        """SELECT f.id, f.container_id, f.dev, f.inode, f.size, p.value AS ph, d.value AS dh,
                  COALESCE(ie.value, b3.value) AS ident
           FROM files f JOIN roots r ON r.id = f.root_id
           JOIN hashes p ON p.file_id = f.id AND p.kind = 'phash'
           JOIN hashes d ON d.file_id = f.id AND d.kind = 'dhash'
           LEFT JOIN hashes ie ON ie.file_id = f.id AND ie.kind = 'img_exact'
           LEFT JOIN hashes b3 ON b3.file_id = f.id AND b3.kind = 'blake3'
           WHERE f.state = 'present' AND r.enabled = 1""")
    while rows := cur.fetchmany(_LOAD_BATCH):
        for fid, cont, dev, ino, size, p, d, ident in rows:
            v = int.from_bytes(p, "big")
            if not _MIN_BITS <= v.bit_count() <= _MAX_BITS:
                continue
            loose = cont == 0
            cols["id"].append(fid)
            cols["loose"].append(loose)
            # the same file seen twice (a hard link) is one physical copy; a member is its own
            cols["dev"].append(int(dev or 0) if loose else -1)
            cols["ino"].append(int(ino or 0) if loose else fid)
            cols["ident"].append(int.from_bytes(bytes(ident[:8]), "big", signed=True) if ident else 0)
            cols["size"].append(int(size or 0))
            ph.append(v)
            dh.append(int.from_bytes(d, "big"))
    out = {k: np.frombuffer(v, dtype=np.int64) for k, v in cols.items()}
    out["ph"] = np.frombuffer(ph, dtype=np.uint64)
    out["dh"] = np.frombuffer(dh, dtype=np.uint64)
    if len(out["id"]) and np.any(np.diff(out["id"]) <= 0):
        srt = np.argsort(out["id"], kind="stable")
        out = {k: v[srt] for k, v in out.items()}
    out["loose"] = out["loose"].astype(bool)
    return out


def _accept(p: dict[str, np.ndarray]) -> Callable[[np.ndarray, np.ndarray], np.ndarray]:
    """The pairs worth keeping: at least one loose photo (two archive members are
    not actionable, and Takeouts repeat a lot), two physical files, and two
    different images (copies with the same image data are already exact or
    same-photo duplicates)."""
    loose, dev, ino, ident = p["loose"], p["dev"], p["ino"], p["ident"]

    def accept(i: np.ndarray, j: np.ndarray) -> np.ndarray:
        same_file = (dev[i] == dev[j]) & (ino[i] == ino[j])
        same_data = (ident[i] != 0) & (ident[i] == ident[j])
        return (loose[i] | loose[j]) & ~same_file & ~same_data
    return accept


def rebuild_pairs(conn: sqlite3.Connection, progress: Callable[..., None] | None = None,
                  log: Callable[[str, str], None] | None = None) -> int:
    """Recompute ``similar_pairs`` from the stored perceptual hashes.

    Pairs between two loose photos go to the review queue; pairs between a
    loose photo and an archive member feed the archive coverage report.
    Copies with the same image data are already exact or same-photo
    duplicates and are left out. ``progress(step=, done=, todo=, unit=)``
    hears how far it is, for the scan's status.

    Memory stays bounded (safe-first rule): the fingerprints as flat arrays
    (~80 bytes per photo with the search's own, ~105 MB for 1.3M photos), one
    search step (``CHUNK``, ~80 MB) and at most ``PASS_PAIRS`` pairs (~40 MB)
    before they are written. The photos are compared a range at a time, in file
    id order; each range's pairs are merged with the stored ones for those ids
    and only the difference is written, one transaction per range.
    """
    from .control import fmt_seconds

    say = progress or (lambda **kw: None)
    note = log or (lambda level, msg: None)
    say(step="loading the photos' fingerprints")
    p = _load(conn)
    n = len(p["id"])
    # ``done`` counts the photos whose pairs are compared and saved, so it only
    # reaches the end when nothing is left (scan #30: it showed 99.9%,
    # "finishing", for hours while the pairs were still being saved).
    # ``current`` says what the range is doing, so it is never silent.
    say(step=f"comparing {n:,} photos", unit="photos", done=0, todo=n, current="")
    finder = PairFinder(p["ph"]) if n >= 2 else None
    accept = _accept(p)
    ids, dh, size = p["id"], p["dh"], p["size"]
    total, lo, step, first = 0, 0, n, True
    began, written = time.monotonic(), [0, 0, 0]
    while finder is not None and lo < n:
        start, t0 = lo, time.monotonic()

        def tick(done: int, todo: int, start: int = start) -> None:
            say(current=f"comparing photos {start + 1:,} to {finder.hi_now:,}: round {done} of {todo}")
        hi, pi, pj, pd = finder.run(lo, min(n, lo + step), accept, PASS_PAIRS, on_round=tick)
        t1 = time.monotonic()
        a_from = None if first else int(ids[lo])
        a_to = None if hi >= n else int(ids[hi])
        a, b = ids[pi], ids[pj]
        dd = _popcount64(dh[pi] ^ dh[pj])
        sz = np.maximum(size[pi], size[pj])
        shown = p["loose"][pi] & p["loose"][pj]  # pairs Review shows get sort keys
        del pi, pj
        label = f"saving the pairs of photos {start + 1:,} to {hi:,}"
        found = len(a)
        say(current=label)

        def saved(k: int, label: str = label, found: int = found) -> None:
            say(current=f"{label}: {k:,} of {found:,} pairs")
        t2 = time.monotonic()
        timings = [0.0, 0.0]  # [waiting for the index, writing to disk]
        adds, dels, upds = _write_range(conn, a, b, pd, dd, sz, shown, a_from, a_to, on_batch=saved, timings=timings)
        t3 = time.monotonic()
        written = [written[0] + adds, written[1] + dels, written[2] + upds]
        if t3 - t0 >= RANGE_LOG_SECONDS or (first and hi >= n):
            # where the time goes, for a slow disk (scan #30: hours with no way to tell)
            note("info", f"Finding similar photos: photos {start + 1:,} to {hi:,} compared in {fmt_seconds(t1 - t0)}, "
                         f"{found:,} pairs; saved in {fmt_seconds(t3 - t2)} ({fmt_seconds(timings[0])} waiting for the "
                         f"index, {fmt_seconds(timings[1])} writing to disk): {adds:,} added, {dels:,} removed, "
                         f"{upds:,} changed")
        total += len(a)
        if hi < min(n, lo + step):
            step = hi - lo  # cut short: smaller ranges from here
        elif len(a) < PASS_PAIRS // 4:
            step *= 2
        lo, first = hi, False
        say(done=lo if lo < n else n - 1)  # the last one is counted once the work below is done too
    if finder is None:
        _write_range(conn, *(np.empty(0, dtype=np.int64),) * 5, np.empty(0, dtype=bool), None, None)
    say(done=n, current="")
    if finder is not None:
        note("info", f"Finding similar photos: {total:,} pairs among {n:,} photos in "
                     f"{fmt_seconds(time.monotonic() - began)}; {written[0]:,} added, {written[1]:,} removed, "
                     f"{written[2]:,} changed")
    return total


# The Review queue's sort keys of a new pair (review_sort.FILL_SIMILAR), written
# with the pair: filling them afterwards rewrote every new row and four indexes
# a second time, scattered over an array disk (scan #30, 2026-12-15). Only a
# pair of two loose photos has them: one with an archive member is not shown
# in Review and is saved bare (_INSERT_BARE), without reading its file.
_INSERT_BARE = "INSERT INTO similar_pairs(a, b, pdist, ddist) VALUES (:a, :b, :pd, :dd)"
_INSERT = """
    INSERT INTO similar_pairs(a, b, pdist, ddist, sort_size, sort_name, sort_folder, sort_date)
    SELECT :a, :b, :pd, :dd, :sz, fa.name, r.user_path || '/' || fa.dir,
           COALESCE(ma.taken_at, datetime(fa.mtime_ns / 1000000000, 'unixepoch'))
    FROM files fa JOIN roots r ON r.id = fa.root_id LEFT JOIN media ma ON ma.file_id = fa.id
    WHERE fa.id = :a
"""


def _write_range(conn: sqlite3.Connection, a: np.ndarray, b: np.ndarray, pd: np.ndarray, dd: np.ndarray,
                 sz: np.ndarray, shown: np.ndarray, a_from: int | None, a_to: int | None,
                 on_batch: Callable[[int], None] | None = None,
                 timings: list[float] | None = None) -> tuple[int, int, int]:
    """Make the stored pairs with ``a_from <= a < a_to`` (None: no bound) be
    exactly these, sorted by (a, b), writing only the difference (frugal rule).
    ``shown``: the pairs Review shows, saved with their sort keys.
    The stored rows are read a page at a time in key order; every write lands
    behind the page just read, so the next page never sees it. Returns the
    rows (added, removed, changed)."""
    used = 0  # pairs passed through so far, for on_batch

    def want():
        nonlocal used
        for s in range(0, len(a), _WRITE_BATCH):
            yield from zip(a[s:s + _WRITE_BATCH].tolist(), b[s:s + _WRITE_BATCH].tolist(),
                           pd[s:s + _WRITE_BATCH].tolist(), dd[s:s + _WRITE_BATCH].tolist(),
                           sz[s:s + _WRITE_BATCH].tolist(), shown[s:s + _WRITE_BATCH].tolist(), strict=True)
            used = min(len(a), s + _WRITE_BATCH)
    wants = want()
    w = next(wants, None)
    adds: list[tuple] = []
    dels: list[tuple] = []
    upds: list[tuple] = []

    counts = [0, 0, 0]

    def flush() -> None:
        counts[0] += len(adds)
        counts[1] += len(dels)
        counts[2] += len(upds)
        if dels or upds or adds:
            t_wait0 = time.monotonic()
            with db.Tx(conn):
                t_in = time.monotonic()
                if dels:
                    conn.executemany("DELETE FROM similar_pairs WHERE a = ? AND b = ?", dels)
                if upds:
                    conn.executemany("UPDATE similar_pairs SET pdist = ?, ddist = ? WHERE a = ? AND b = ?", upds)
                if adds:
                    keyed = [{"a": r[0], "b": r[1], "pd": r[2], "dd": r[3], "sz": r[4]} for r in adds if r[5]]
                    bare = [{"a": r[0], "b": r[1], "pd": r[2], "dd": r[3]} for r in adds if not r[5]]
                    if keyed:
                        conn.executemany(_INSERT, keyed)
                    if bare:
                        conn.executemany(_INSERT_BARE, bare)
                t_commit0 = time.monotonic()
            t_commit1 = time.monotonic()
            if timings is not None:
                timings[0] += t_in - t_wait0
                timings[1] += t_commit1 - t_commit0
        adds.clear(), dels.clear(), upds.clear()
        if on_batch is not None:
            on_batch(used)

    upper = "" if a_to is None else " AND a < :to"
    after = (-(2**63), -(2**63)) if a_from is None else (a_from, -(2**63))
    while True:
        page = conn.execute(
            "SELECT a, b, pdist, ddist FROM similar_pairs WHERE (a, b) > (:a, :b)" + upper
            + " ORDER BY a, b LIMIT :n",
            {"a": after[0], "b": after[1], "to": a_to, "n": _WRITE_BATCH}).fetchall()
        for row in page:
            have = (row[0], row[1])
            while w is not None and w[:2] < have:
                adds.append(w)
                if len(adds) + len(dels) + len(upds) >= _TX_PAIRS:
                    flush()  # these sort before ``have``: behind the next page too
                w = next(wants, None)
            if w is not None and w[:2] == have:
                if w[2:4] != (row[2], row[3]):
                    upds.append((w[2], w[3], *have))
                w = next(wants, None)
            else:
                dels.append(have)
            if len(adds) + len(dels) + len(upds) >= _TX_PAIRS:
                flush()
        if page:
            after = (page[-1][0], page[-1][1])
        if on_batch is not None:
            on_batch(used)
        if len(adds) + len(dels) + len(upds) >= _TX_PAIRS:
            flush()
        if len(page) < _WRITE_BATCH:
            break
    while w is not None:
        adds.append(w)
        if len(adds) >= _TX_PAIRS:
            flush()
        w = next(wants, None)
    flush()
    return counts[0], counts[1], counts[2]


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
      AND fa.state = 'present' AND fb.state = 'present'
"""


def rebuild_similar_groups(conn: sqlite3.Connection, threshold: int) -> dict:
    """Group loose photos joined by similar pairs within the threshold, leaving
    out pairs marked "not the same photo" or "keep both".

    The pairs are read one at a time, before the write lock is taken, and only
    the photos' sets are kept (a few dict entries per photo in a pair), never
    the list of pairs: millions of rows on a big index (safe-first rule)."""
    comps = _components(r for r in conn.execute(PAIRS_WITH_DECISION, {"t": threshold})
                        if r["decision"] not in _UNLINKED)
    with db.Tx(conn):
        conn.execute("DELETE FROM groups WHERE method = 'similar'")
        return _insert_groups(conn, *comps)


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


def _write_groups(conn: sqlite3.Connection, edges: Iterable) -> dict:
    """Insert one similar group per connected set of ``edges`` (inside a Tx)."""
    return _insert_groups(conn, *_components(edges))


def _components(edges: Iterable) -> tuple[dict[int, list[int]], dict[int, int], dict[int, int]]:
    """The connected sets of ``edges`` (rows with a, b, decision, pdist), read
    once: (members by set, open pairs by set, closest distance by set)."""
    parent: dict[int, int] = {}

    def find(x: int) -> int:
        while parent.setdefault(x, x) != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    open_by_node: dict[int, int] = defaultdict(int)  # counted on each pair's ``a``, summed per set below
    best_by_node: dict[int, int] = {}
    for e in edges:
        a = e["a"]
        ra, rb = find(a), find(e["b"])
        if ra != rb:
            parent[max(ra, rb)] = min(ra, rb)
        if e["decision"] in (None, "later"):
            open_by_node[a] += 1
        best_by_node[a] = min(best_by_node.get(a, 99), e["pdist"])
    comps: dict[int, list[int]] = defaultdict(list)
    for x in list(parent):
        comps[find(x)].append(x)
    open_by_comp: dict[int, int] = defaultdict(int)
    best_by_comp: dict[int, int] = {}
    for x, k in open_by_node.items():
        open_by_comp[find(x)] += k
    for x, d in best_by_node.items():
        c = find(x)
        best_by_comp[c] = min(best_by_comp.get(c, 99), d)
    return comps, open_by_comp, best_by_comp


def _insert_groups(conn: sqlite3.Connection, comps: dict[int, list[int]], open_by_comp: dict[int, int],
                   best_by_comp: dict[int, int]) -> dict:
    """One ``similar`` group per set of two photos or more (inside a Tx)."""
    from .categories import group_category

    now = time.time()
    groups = wasted = files = 0
    for root, members in comps.items():
        if len(members) < 2:
            continue
        info = []
        for i in range(0, len(members), 500):
            chunk = members[i:i + 500]
            marks = ",".join("?" * len(chunk))
            info.extend(conn.execute(
                f"""SELECT f.id, f.size, f.ext, f.dev, f.inode, md.width, md.height, md.taken_at
                    FROM files f LEFT JOIN media md ON md.file_id = f.id WHERE f.id IN ({marks})""",  # noqa: S608 - SC5: placeholders only
                chunk,
            ))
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
        # the sort indexes hold only the pairs Review shows (review_sort.KEYED)
        base = base.replace("FROM similar_pairs sp", f"FROM similar_pairs sp INDEXED BY {index}") \
            + f" AND sp.{review_sort.KEYED}"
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
