import io
import random
import zipfile

import numpy as np
import pytest
from PIL import Image, ImageDraw

from deedoop import db, similar
from deedoop.similar import distance, near_pairs, similar_hashes
from tests.conftest import scan, write


def scene(seed: int, size=(1600, 1200)) -> Image.Image:
    """A photo-like picture: smooth shapes, which perceptual hashes are made for."""
    r = random.Random(seed)
    im = Image.new("RGB", size, tuple(r.randrange(256) for _ in range(3)))
    d = ImageDraw.Draw(im)
    w, h = size
    for _ in range(25):
        x, y, s = r.randrange(w), r.randrange(h), r.randrange(w // 30, w // 4)
        d.ellipse((x, y, x + s, y + s), fill=tuple(r.randrange(256) for _ in range(3)))
    return im


def jpg(im: Image.Image, quality=92) -> bytes:
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=quality)
    return buf.getvalue()


def saver(im: Image.Image) -> bytes:
    """What Google "Storage saver" does: smaller and harder compressed."""
    return jpg(im.resize((im.width // 2, im.height // 2)), quality=55)


# -- hashes and pairs ------------------------------------------------------------


def test_perceptual_hashes_survive_resizing_and_recompression():
    a = similar_hashes(jpg(scene(1)))
    b = similar_hashes(saver(scene(1)))
    c = similar_hashes(jpg(scene(2)))
    assert set(a) == {"phash", "dhash"} and len(a["phash"]) == 8
    assert distance(a["phash"], b["phash"]) <= 4
    assert distance(a["dhash"], b["dhash"]) <= 6
    assert distance(a["phash"], c["phash"]) > 12


def test_png_and_rotation_tag():
    im = scene(3)
    buf = io.BytesIO()
    im.save(buf, "PNG")
    assert distance(similar_hashes(buf.getvalue())["phash"], similar_hashes(jpg(im))["phash"]) <= 4
    # a copy stored sideways with an EXIF rotation tag is the same photo once rotated
    ex = Image.Exif()
    ex[0x0112] = 6  # rotate 90 CW to display
    side = io.BytesIO()
    im.transpose(Image.Transpose.ROTATE_90).save(side, "JPEG", quality=90, exif=ex.tobytes())
    assert distance(similar_hashes(side.getvalue())["phash"], similar_hashes(jpg(im))["phash"]) <= 4


def test_garbage_gets_a_reason():
    assert "sim_none" in similar_hashes(b"not an image")


def test_near_pairs_matches_brute_force():
    rng = np.random.default_rng(7)
    n = 1500
    h = rng.integers(0, 2**63, n, dtype=np.uint64) * np.uint64(2)
    for k in range(0, 600, 2):  # plant pairs at every distance 0..14
        flips = rng.choice(64, size=k % 15, replace=False)
        h[k + 1] = h[k] ^ np.uint64(sum(1 << int(f) for f in flips))
    pi, pj, pd = near_pairs(h, 10)
    got = {(int(a), int(b), int(d)) for a, b, d in zip(pi, pj, pd, strict=True)}
    vals = [int(x) for x in h]
    want = {(i, j, (vals[i] ^ vals[j]).bit_count()) for i in range(n) for j in range(i + 1, n)
            if (vals[i] ^ vals[j]).bit_count() <= 10}
    assert got == want and len(want) >= 200


# -- scan, groups, review --------------------------------------------------------------


@pytest.fixture
def photos(unraid, conn):
    m = unraid.mnt
    write(m / "disk1/Photos/2019/IMG_0001.JPG", jpg(scene(1)))
    write(m / "disk1/Photos/2019/IMG_0002.JPG", jpg(scene(2)))
    write(m / "disk1/Photos/2019/IMG_0003.JPG", jpg(scene(3)))
    write(m / "disk2/Photos/google/IMG_0001.jpg", saver(scene(1)))  # Storage saver copy
    write(m / "disk2/Photos/google/edit.jpg", saver(scene(2)))
    write(m / "disk2/Photos/google/other.jpg", jpg(scene(9)))
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("Takeout/Google Photos/2019/IMG_0003.JPG", saver(scene(3)))
        z.writestr("Takeout/Google Photos/2019/new.jpg", jpg(scene(11)))
    write(m / "disk2/Photos/Takeout/takeout-20240101T000000Z-001.zip", buf.getvalue())
    db.set_settings(conn, {"shares": ["Photos"], "takeout_paths": [str(m / "user/Photos/Takeout")]})
    return m


def names(conn, a, b):
    q = "SELECT name FROM files WHERE id = ?"
    return {conn.execute(q, (a,)).fetchone()[0], conn.execute(q, (b,)).fetchone()[0]}


def test_scan_finds_similar_pairs_groups_and_archive_coverage(unraid, conn, photos):
    s = scan(unraid)
    pairs = conn.execute("SELECT * FROM similar_pairs").fetchall()
    loose = [p for p in pairs if names(conn, p["a"], p["b"]) <= {"IMG_0001.JPG", "IMG_0001.jpg", "IMG_0002.JPG",
                                                                    "edit.jpg"}]
    assert len(loose) == 2 and all(p["pdist"] <= 4 for p in loose)
    assert s["similar_groups"] == 2
    g = conn.execute("SELECT * FROM groups WHERE method = 'similar' ORDER BY wasted DESC").fetchall()
    assert all(x["pending"] == 1 and x["copies"] == 2 for x in g)
    # the original is the suggested keeper, so the small copy is what could go
    small = conn.execute("SELECT size FROM files WHERE name = 'IMG_0001.jpg'").fetchone()[0]
    assert small in {x["wasted"] for x in g}
    # suggestions are not counted in the dashboard total
    from deedoop.queries import index_stats

    st = index_stats(conn, unraid.db_path)
    assert st["total_wasted"] == 0 and st["similar_pending"] == 2
    # the Takeout's resized IMG_0003 counts as "similar photo on disk"
    a = conn.execute("SELECT * FROM archives").fetchone()
    assert (a["cov_similar"], a["cov_new"], a["version"]) == (1, 1, 2)


def test_review_decisions_survive_rescans_and_renames(unraid, conn, photos):
    scan(unraid)
    t = 8
    first = similar.queue(conn, t)[0]
    assert similar.decide(conn, first["a"], first["b"], "not_dup")
    similar.rebuild_similar_groups(conn, t)
    assert similar.counts(conn, t)["open"] == 1
    assert conn.execute("SELECT COUNT(*) FROM groups WHERE method = 'similar'").fetchone()[0] == 1
    # rename one photo of the rejected pair: the verdict follows the image data
    gone = names(conn, first["a"], first["b"])
    src = next(p for p in (photos / "disk1/Photos/2019").iterdir() if p.name in gone)
    src.rename(src.with_name("renamed.JPG"))
    scan(unraid)
    assert similar.counts(conn, t) == {"pairs": 2, "open": 1, "later": 0, "decided": 1}
    nxt = similar.queue(conn, t)[0]
    similar.decide(conn, nxt["a"], nxt["b"], "keep_a")
    similar.rebuild_similar_groups(conn, t)
    assert conn.execute("SELECT pending FROM groups WHERE method = 'similar'").fetchone()[0] == 0
    similar.undo(conn, nxt["a"], nxt["b"])
    assert similar.counts(conn, t)["open"] == 1


def test_threshold_and_backfill(unraid, conn, photos):
    db.set_settings(conn, {"similar_matching": False})
    scan(unraid)
    loose_phash = ("SELECT COUNT(*) FROM hashes h JOIN files f ON f.id = h.file_id "
                   "WHERE h.kind = 'phash' AND f.container_id = 0")
    assert conn.execute(loose_phash).fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM groups WHERE method = 'similar'").fetchone()[0] == 0
    # an archive indexed before milestone 4 is read once more
    conn.execute("UPDATE archives SET version = 1, indexed_at = 0")
    db.set_settings(conn, {"similar_matching": True, "similar_threshold": 0})
    scan(unraid)  # photos already hashed by the image pass get their perceptual hashes now
    assert conn.execute(loose_phash).fetchone()[0] == 6
    a = conn.execute("SELECT version, indexed_at FROM archives").fetchone()
    assert a["version"] == 2 and a["indexed_at"] > 0
    strict = similar.counts(conn, 0)["pairs"]
    assert strict < similar.counts(conn, 10)["pairs"]


def test_review_pages(unraid, conn, photos):
    from tests.test_web import make_client

    scan(unraid)
    # the scan fills the sort keys of every pair Review shows (review_sort.py), and only theirs
    assert not conn.execute("SELECT 1 FROM similar_pairs sp JOIN files fa ON fa.id = sp.a JOIN files fb ON fb.id = sp.b "
                            "WHERE fa.container_id = 0 AND fb.container_id = 0 AND (sort_size IS NULL "
                            "OR sort_name IS NULL OR sort_folder IS NULL OR sort_date IS NULL)").fetchone()
    assert not conn.execute("SELECT 1 FROM similar_pairs sp JOIN files fa ON fa.id = sp.a JOIN files fb ON fb.id = sp.b "
                            "WHERE (fa.container_id != 0 OR fb.container_id != 0) AND sort_size IS NOT NULL").fetchone()
    with make_client(unraid) as client:
        r = client.get("/review")
        assert r.status_code == 200 and "suggested keeper" in r.text and "Keep left" in r.text
        assert "pHash distance" in r.text
        pair = similar.queue(conn, 8)[0]
        r = client.post("/review/decide", data={"a": pair["a"], "b": pair["b"], "decision": "keep_a"})
        assert r.status_code == 200  # redirected to the next pair
        r = client.get("/review?view=decided")
        assert "Same photo, keep" in r.text and "Undo" in r.text
        r = client.post("/review/threshold", data={"threshold": "3"})
        assert db.get_settings(conn)["similar_threshold"] == 3
        r = client.get("/duplicates?method=similar")
        assert r.status_code == 200 and "Similar photos" in r.text
        fid = conn.execute("SELECT id FROM files WHERE name = 'IMG_0002.JPG'").fetchone()[0]
        r = client.get(f"/file/{fid}")
        assert "Similar photos" in r.text and "edit.jpg" in r.text
        aid = conn.execute("SELECT file_id FROM archives").fetchone()[0]
        r = client.get(f"/archives/{aid}?status=similar")
        assert "IMG_0003.JPG" in r.text
        assert client.get("/").status_code == 200


# -- issue #78: a Review decision rebuilds only the groups it can change -----------------


def _graph(conn, n=12, pairs=((1, 2), (2, 3), (3, 4), (5, 6), (6, 7), (8, 9), (10, 11), (11, 12), (4, 10))):
    conn.execute("INSERT INTO roots(id, path, disk, user_path, created_at) "
                 "VALUES (1, '/mnt/disk1/Photos', 'disk1', '/mnt/user/Photos', 0)")
    for i in range(1, n + 1):
        conn.execute("INSERT INTO files(id, root_id, dir, name, size, mtime_ns, dev, inode, nlink, ext, last_seen_run) "
                     "VALUES (?, 1, 'p', ?, ?, 0, 1, ?, 1, 'jpg', 1)", (i, f"{i}.jpg", 1000 + i, i))
        # 12 is a copy of 1: same image data, so a decision on 1 applies to 12 too
        conn.execute("INSERT INTO hashes VALUES (?, 'img_exact', ?)", (i, bytes([1 if i == 12 else i]) * 16))
    conn.executemany("INSERT INTO similar_pairs(a, b, pdist, ddist) VALUES (?, ?, ?, 0)",
                     [(a, b, (a + b) % 5) for a, b in pairs])


def _groups(conn):
    return {(r["key"], r["pending"], r["wasted"], r["score"], frozenset(
        x[0] for x in conn.execute("SELECT file_id FROM group_members WHERE group_id = ?", (r["id"],))))
        for r in conn.execute("SELECT * FROM groups WHERE method = 'similar'")}


def test_a_decision_rebuilds_only_its_groups_and_agrees_with_a_full_rebuild(conn):
    _graph(conn)
    similar.rebuild_similar_groups(conn, 8)
    steps = [(2, 3, "not_dup"), (5, 6, "keep_a"), (11, 12, "both"), (3, 4, "later"), (1, 2, "not_dup"),
             (4, 10, "keep_b")]
    for a, b, d in steps:
        assert similar.decide(conn, a, b, d)
        similar.rebuild_similar_around(conn, 8, a, b)
        got = _groups(conn)
        similar.rebuild_similar_groups(conn, 8)
        assert got == _groups(conn), (a, b, d)
    # undo, one at a time, in any order
    for a, b, _ in reversed(steps):
        similar.undo(conn, a, b)
        similar.rebuild_similar_around(conn, 8, a, b)
        got = _groups(conn)
        similar.rebuild_similar_groups(conn, 8)
        assert got == _groups(conn), (a, b)


def test_a_decision_leaves_other_groups_alone(conn):
    _graph(conn)
    similar.rebuild_similar_groups(conn, 8)
    conn.execute("UPDATE groups SET built_at = 0")
    similar.decide(conn, 6, 7, "not_dup")
    trace: list[str] = []
    conn.set_trace_callback(trace.append)
    similar.rebuild_similar_around(conn, 8, 6, 7)
    conn.set_trace_callback(None)
    assert not any("DELETE FROM groups WHERE method = 'similar'" in s for s in trace)
    rebuilt = {r[0] for r in conn.execute("SELECT key FROM groups WHERE method = 'similar' AND built_at > 0")}
    assert rebuilt == {"s5"}  # 5-6 stays a group; 7 is on its own now
    assert conn.execute("SELECT COUNT(*) FROM groups WHERE method = 'similar' AND built_at = 0").fetchone()[0] == 2


def test_gone_photos_are_excluded_from_review_and_similar_groups(conn):
    """Quarantined/gone photos must not appear in Review queue, counts, or similar groups."""
    _graph(conn, n=3, pairs=((1, 2), (2, 3)))
    assert {(r["a"], r["b"]) for r in similar.queue(conn, 8)} == {(1, 2), (2, 3)}
    assert similar.counts(conn, 8)["pairs"] == 2

    conn.execute("UPDATE files SET state = 'gone' WHERE id = 1")
    assert [(r["a"], r["b"]) for r in similar.queue(conn, 8)] == [(2, 3)]
    assert similar.counts(conn, 8)["pairs"] == 1
    assert similar.counts(conn, 8)["open"] == 1

    similar.rebuild_similar_groups(conn, 8)
    members = {r[0] for r in conn.execute("SELECT file_id FROM group_members")}
    assert members == {2, 3}


def test_insert_groups_chunks_over_500_members(conn):
    """M3: a component with >500 photos must chunk IN (...) without OperationalError."""
    n = 600
    conn.execute("INSERT INTO roots(id, path, disk, user_path, created_at) "
                 "VALUES (1, '/mnt/disk1/Photos', 'disk1', '/mnt/user/Photos', 0)")
    conn.executemany(
        "INSERT INTO files(id, root_id, dir, name, size, mtime_ns, dev, inode, nlink, ext, last_seen_run) "
        "VALUES (?, 1, 'p', ?, ?, 0, 1, ?, 1, 'jpg', 1)",
        [(i, f"{i}.jpg", 1000 + i, i) for i in range(1, n + 1)],
    )
    conn.executemany(
        "INSERT INTO hashes VALUES (?, 'img_exact', ?)",
        [(i, i.to_bytes(4, "big") * 4) for i in range(1, n + 1)],
    )
    conn.executemany(
        "INSERT INTO similar_pairs(a, b, pdist, ddist) VALUES (?, ?, 1, 0)",
        [(i, i + 1) for i in range(1, n)],
    )
    res = similar.rebuild_similar_groups(conn, 8)
    assert res["groups"] == 1 and res["files"] == n
    assert conn.execute("SELECT COUNT(*) FROM group_members").fetchone()[0] == n


def test_clear_pairs_batches_without_rowid_table(conn):
    """H6: engine._clear_pairs deletes WITHOUT ROWID pair tables in bounded batches."""
    from deedoop import engine

    _graph(conn, n=6, pairs=[(1, 2), (2, 3), (3, 4), (4, 5), (5, 6)])
    trace: list[str] = []
    conn.set_trace_callback(trace.append)
    engine._clear_pairs(conn, "similar_pairs", batch=2)
    conn.set_trace_callback(None)
    assert conn.execute("SELECT COUNT(*) FROM similar_pairs").fetchone()[0] == 0
    assert sum(s.startswith("BEGIN IMMEDIATE") for s in trace) == 3
