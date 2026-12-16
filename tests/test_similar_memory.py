"""The similar-photo search keeps its memory bounded (safe-first rule).

A user's scan #29 (2026-12-13) was killed for memory in "Finding similar photos
› comparing 1,263,678 photos": one search round built arrays as long as every
photo times the size of its bucket, then every pair, row and tuple was held at
once. The search now works in steps of ``CHUNK`` comparisons, holds at most
``PASS_PAIRS`` pairs, and writes each range of photos' pairs before the next.
These tests check it finds exactly what the old all-at-once search found, and
that the write leaves the table as a full rebuild would.
"""

from __future__ import annotations

import itertools
import random
import tracemalloc

import numpy as np
import pytest

from deedoop import db, similar


def _old_near_pairs(hashes: np.ndarray, max_distance: int = 10) -> set[tuple[int, int, int]]:
    """The search as it was before 2026-12-14, all rounds at once (reference)."""
    n = len(hashes)
    radius = max_distance // 4
    masks = [0] + [sum(1 << b for b in bits) for r in range(1, radius + 1)
                   for bits in itertools.combinations(range(16), r)]
    found = set()
    for part in range(4):
        seg = ((hashes >> np.uint64(16 * part)) & np.uint64(0xFFFF)).astype(np.int64)
        order = np.argsort(seg, kind="stable")
        bucket_n = np.bincount(seg, minlength=1 << 16)
        bucket_start = np.cumsum(bucket_n) - bucket_n
        bucket_n[bucket_n > similar._MAX_BUCKET] = 0
        for m in masks:
            keys = seg ^ m
            counts = bucket_n[keys]
            total = int(counts.sum())
            if not total:
                continue
            qi = np.repeat(np.arange(n), counts)
            starts = np.repeat(bucket_start[keys], counts)
            offs = np.arange(total) - np.repeat(np.cumsum(counts) - counts, counts)
            qj = order[starts + offs]
            qi, qj = qi[qi < qj], qj[qi < qj]
            d = np.array([(int(x) ^ int(y)).bit_count() for x, y in zip(hashes[qi], hashes[qj], strict=True)])
            ok = d <= max_distance if len(d) else np.zeros(0, dtype=bool)
            found |= set(zip(qi[ok].tolist(), qj[ok].tolist(), d[ok].tolist(), strict=True))
    return found


def _crowded(n: int, templates: int, flips: int, seed: int) -> np.ndarray:
    """Hashes in clusters, like real photos: crowded buckets, some past the cap."""
    rng = np.random.default_rng(seed)
    base = rng.integers(0, 2**63, templates, dtype=np.uint64) * np.uint64(2) + np.uint64(1)
    h = base[rng.integers(0, templates, n)]
    for _ in range(flips):
        pos = rng.integers(0, 64, n).astype(np.uint64)
        h = h ^ np.where(rng.random(n) < 0.5, np.uint64(1) << pos, np.uint64(0))
    return h


@pytest.mark.parametrize("seed", range(3))
def test_steps_and_passes_find_exactly_what_the_old_search_found(monkeypatch, seed):
    h = _crowded(1500, templates=4, flips=10, seed=seed)  # buckets past _MAX_BUCKET too
    want = _old_near_pairs(h)
    assert len(want) > 1000
    monkeypatch.setattr(similar, "CHUNK", 97)  # many small steps
    finder = similar.PairFinder(h)
    got, lo, passes = [], 0, 0
    while lo < finder.n:
        hi, pi, pj, pd = finder.run(lo, finder.n, budget=500)
        assert hi > lo
        assert len(pi) <= 500 + 97  # the budget, plus the step that went past it
        assert np.all(np.diff(pi) >= 0)  # sorted, ready to merge
        got += list(zip(pi.tolist(), pj.tolist(), pd.tolist(), strict=True))
        lo, passes = hi, passes + 1
    assert passes > 3
    assert len(got) == len(set(got))  # each pair once, with no set of pairs seen
    assert set(got) == want


def test_near_pairs_finds_each_pair_once_across_parts():
    h = np.array([0, 1, 3, 0xFFFF, 0xFFFF0000FFFF0000], dtype=np.uint64)  # pairs close in several parts
    pi, pj, pd = similar.near_pairs(h)
    got = list(zip(pi.tolist(), pj.tolist(), pd.tolist(), strict=True))
    assert len(got) == len(set(got)) and set(got) == _old_near_pairs(h)


def test_a_step_stays_small_whatever_the_bucket(monkeypatch):
    """The old search held a whole round: here 40k photos x 400 per bucket,
    16M comparisons, several hundred MB. A step is ``CHUNK`` comparisons."""
    monkeypatch.setattr(similar, "CHUNK", 1 << 14)
    rng = np.random.default_rng(1)
    h = rng.integers(0, 2**63, 100, dtype=np.uint64)[rng.integers(0, 100, 40_000)]  # 100 buckets of ~400
    finder = similar.PairFinder(h, max_distance=3)  # one mask per part: few rounds, each a crowded one
    tracemalloc.start()
    try:
        base = tracemalloc.get_traced_memory()[0]
        lo = 0
        while lo < finder.n:
            lo, *_ = finder.run(lo, finder.n, budget=20_000)
        peak = tracemalloc.get_traced_memory()[1] - base
    finally:
        tracemalloc.stop()
    assert peak < 16 * 2**20, peak


# -- rebuild_pairs: ranges written one at a time ---------------------------------------


def _index(path, seed: int, n: int = 1200):
    rnd = random.Random(seed)
    db.init(path)
    c = db.connect(path)
    templates = [rnd.getrandbits(64) | 1 for _ in range(8)]
    with db.Tx(c):
        c.execute("INSERT INTO roots(id, path, disk, share, user_path, created_at) "
                  "VALUES (1, '/mnt/disk1/p', 'disk1', 'p', '/mnt/user/p', 0)")
        for i in range(1, n + 1):
            container = 0 if rnd.random() < 0.8 else 1
            inode = i if rnd.random() < 0.95 else i - 1  # a few hard links
            c.execute("INSERT INTO files(id, root_id, dir, name, container_id, size, mtime_ns, dev, inode, nlink, "
                      "ext, last_seen_run) VALUES (?, 1, 'd', ?, ?, 100, 0, ?, ?, 1, 'jpg', 1)",
                      (i * 3, f"f{i}", container, 2049 if container == 0 else 0, inode))
            v = rnd.choice(templates)
            for _ in range(rnd.randrange(0, 8)):
                v ^= 1 << rnd.randrange(64)
            ident = b"%08d" % (i // 2 if rnd.random() < 0.1 else 10**6 + i)  # some share image data
            c.executemany("INSERT INTO hashes(file_id, kind, value) VALUES (?, ?, ?)",
                          [(i * 3, "phash", v.to_bytes(8, "big")),
                           (i * 3, "dhash", rnd.getrandbits(64).to_bytes(8, "big")),
                           (i * 3, "img_exact", ident + bytes(24))])
    return c


def _expected(c) -> set[tuple]:
    """The pairs by brute force, with the rules of the old rebuild_pairs."""
    rows = c.execute("""SELECT f.id, f.container_id, f.dev, f.inode, p.value AS ph, d.value AS dh, i.value AS ident
                        FROM files f JOIN hashes p ON p.file_id = f.id AND p.kind = 'phash'
                        JOIN hashes d ON d.file_id = f.id AND d.kind = 'dhash'
                        LEFT JOIN hashes i ON i.file_id = f.id AND i.kind = 'img_exact'
                        WHERE f.state = 'present'""").fetchall()
    out = set()
    for x, y in itertools.combinations(rows, 2):
        px, py = int.from_bytes(x["ph"], "big"), int.from_bytes(y["ph"], "big")
        if not all(similar._MIN_BITS <= v.bit_count() <= similar._MAX_BITS for v in (px, py)):
            continue
        d = (px ^ py).bit_count()
        if d > similar.MAX_DISTANCE or (x["container_id"] and y["container_id"]):
            continue
        phys = [(r["dev"], r["inode"]) if r["container_id"] == 0 else ("m", r["id"]) for r in (x, y)]
        if phys[0] == phys[1] or x["ident"] == y["ident"]:
            continue
        a, b = sorted((x["id"], y["id"]))
        out.add((a, b, d, (int.from_bytes(x["dh"], "big") ^ int.from_bytes(y["dh"], "big")).bit_count()))
    return out


def _table(c) -> set[tuple]:
    return {tuple(r) for r in c.execute("SELECT a, b, pdist, ddist FROM similar_pairs")}


@pytest.mark.parametrize("seed", range(3))
def test_rebuild_in_ranges_leaves_what_a_full_rebuild_would(tmp_path, monkeypatch, seed):
    c = _index(tmp_path / "i.db", seed)
    monkeypatch.setattr(similar, "PASS_PAIRS", 300)
    monkeypatch.setattr(similar, "_WRITE_BATCH", 37)
    monkeypatch.setattr(similar, "_LOAD_BATCH", 50)
    seen, lines = [], []
    monkeypatch.setattr(similar, "RANGE_LOG_SECONDS", 0)
    n = similar.rebuild_pairs(c, progress=lambda **kw: seen.append(kw), log=lambda lv, m: lines.append(m))
    want = _expected(c)
    assert len(want) > 1000 and _table(c) == want and n == len(want)
    todo = next(kw["todo"] for kw in seen if kw.get("unit") == "photos")
    dones = [kw["done"] for kw in seen if "done" in kw]
    assert todo > 1000 and dones[-1] == todo  # counted in photos
    assert dones.count(todo) == 1 and dones == sorted(dones)  # the end only once all is saved; never backwards
    currents = [kw["current"] for kw in seen if kw.get("current")]
    assert any(t.startswith("comparing photos 1 to") for t in currents)
    assert any(t.startswith("saving the pairs of photos") and "pairs" in t.split(":")[-1] for t in currents)
    # sort keys only on the pairs Review shows: two loose photos (the index's 7.3 GB, 2026-12-15)
    keyed = """SELECT sp.sort_size IS NOT NULL AS k, fa.container_id = 0 AND fb.container_id = 0 AS shown, COUNT(*)
               FROM similar_pairs sp JOIN files fa ON fa.id = sp.a JOIN files fb ON fb.id = sp.b GROUP BY 1, 2"""
    got = {(r[0], r[1]): r[2] for r in c.execute(keyed)}
    assert set(got) == {(1, 1), (0, 0)}, got  # both kinds are there, each keyed as it should be
    assert len(lines) > 3 and "compared in" in lines[0] and "writing to disk" in lines[0]  # one per range
    assert lines[-1].startswith(f"Finding similar photos: {n:,} pairs among") and f"{n:,} added, 0 removed" in lines[-1]

    # the sort keys written with each pair are the ones the old second pass filled in
    with_keys = {tuple(r) for r in c.execute("SELECT a, b, sort_size, sort_name, sort_folder, sort_date FROM similar_pairs")}
    with db.Tx(c):
        c.execute("UPDATE similar_pairs SET sort_size = NULL, sort_name = NULL, sort_folder = NULL, sort_date = NULL")
        from deedoop import review_sort
        review_sort.fill(c, "similar_pairs")
    assert {tuple(r) for r in c.execute("SELECT a, b, sort_size, sort_name, sort_folder, sort_date "
                                        "FROM similar_pairs")} == with_keys

    # stale rows anywhere (before the first id, between ranges, after the last) go;
    # photos that changed, went or came are reflected; rows already right are left alone
    with db.Tx(c):
        c.execute("INSERT OR REPLACE INTO similar_pairs(a, b, pdist, ddist) "
                  "VALUES (3, 6, 63, 63), (1800, 1803, 63, 63), (3597, 3600, 63, 63)")
        c.execute("UPDATE files SET state = 'gone' WHERE id % 7 = 0")
        c.execute("UPDATE hashes SET value = ? WHERE kind = 'phash' AND file_id % 11 = 0", (bytes(8),))
        c.execute("UPDATE similar_pairs SET ddist = 99 WHERE a % 5 = 0")
    have = _table(c)
    before = c.total_changes
    similar.rebuild_pairs(c)
    want2 = _expected(c)
    assert _table(c) == want2
    keys = {p[:2] for p in want2}
    adds = {p[:2] for p in want2} - {p[:2] for p in have}
    writes = len(want2 - have) + len({p[:2] for p in have} - keys) + len(adds)  # + sort keys of the new rows
    assert 0 < c.total_changes - before <= writes + 3  # only the difference (+ sort keys of the 3 planted rows)


def test_rebuild_with_too_few_photos_empties_the_table(tmp_path):
    c = _index(tmp_path / "i.db", 1, n=2)
    with db.Tx(c):
        c.execute("UPDATE hashes SET value = ? WHERE kind = 'phash' AND file_id = 6", (bytes(8),))  # blank: skipped
        c.execute("INSERT INTO similar_pairs(a, b, pdist, ddist) VALUES (3, 6, 1, 1)")
    assert similar.rebuild_pairs(c) == 0 and _table(c) == set()


def test_the_range_read_walks_the_primary_key(tmp_path):
    c = _index(tmp_path / "i.db", 0, n=10)
    plan = " ".join(r[3] for r in c.execute(
        "EXPLAIN QUERY PLAN SELECT a, b, pdist, ddist FROM similar_pairs WHERE (a, b) > (?, ?) AND a < ? "
        "ORDER BY a, b LIMIT 10", (0, 0, 9)))
    assert "SEARCH similar_pairs USING PRIMARY KEY" in plan and "TEMP B-TREE" not in plan, plan


def test_the_scan_page_counts_photos_and_says_what_the_range_is_doing(unraid):
    """Scan #30 showed "1,263,678 of 1,263,678 files · finishing" for hours while
    the pairs were still being saved: the count is in photos, and the line under
    it says what is going on."""
    from fastapi.testclient import TestClient

    from deedoop.web.app import create_app
    from deedoop.worker import Worker
    from tests.conftest import ensure_admin, sign_in

    ensure_admin(unraid)
    w = Worker(unraid)
    c = db.connect(unraid.db_path)
    try:
        jid = db.enqueue_job(c, "scan")
        c.execute("UPDATE jobs SET state = 'running' WHERE id = ?", (jid,))
    finally:
        c.close()
    w.current_job = jid
    w.status.reset(job=jid, type="scan", phase="starting")
    w.status.set(plan=["walk", "similar"])
    w.status.disk("disk1", state="finished")
    w.status.set(phase="similar")
    w.status.set(step="comparing 1,263,678 photos", unit="photos", done=738_532, todo=1_263_678,
                 current="saving the pairs of photos 738,533 to 1,107,798: 120,000 of 183,997 pairs")
    with TestClient(create_app(unraid, worker=w, start_worker=False)) as cl:
        sign_in(cl, unraid)
        html = cl.get("/").text
    assert "738,532 of 1,263,678 photos" in html and "of 1,263,678 files" not in html
    assert "saving the pairs of photos 738,533 to 1,107,798: 120,000 of 183,997 pairs" in html
    w.status.set(phase="media_pairs")
    assert w.status.snapshot()["current"] == ""  # a new phase starts without the last one's line
