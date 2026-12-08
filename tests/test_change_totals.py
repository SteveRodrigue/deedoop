"""A change or its undo moves the saved page totals by what it touched,
instead of counting the whole index again (found live, 2026-12-07: after
Change #20 on ~1.9M files on an array disk the job spent 7 minutes on the
Dashboard numbers and over 8 on the files per disk)."""

import json
import os

from deedoop import changes, db, queries, totals
from deedoop.benchmark import BenchConfig
from deedoop.control import Control, Status
from deedoop.worker import execute
from tests.conftest import write
from tests.test_similar import photos  # noqa: F401  (fixture)

HEAVY = ("index_stats", "wasted_by_category", "per_disk", "root_counts", "same_path_on_two_disks", "file_errors")


def _job(cfg, jid: int) -> None:
    c = db.connect(cfg.db_path)
    try:
        job = dict(c.execute("SELECT * FROM jobs WHERE id = ?", (jid,)).fetchone())
    finally:
        c.close()
    state, error, _ = execute(cfg, BenchConfig(), job, json.loads(job["params"] or "{}"), Control(), Status())
    assert state == "done", error
    c = db.connect(cfg.db_path)
    try:
        c.execute("UPDATE jobs SET state = 'done' WHERE id = ?", (jid,))
    finally:
        c.close()


def _fresh(c) -> dict:
    return {"dashboard": totals.dashboard(c), "disks": totals.disks(c), "method_counts": totals.method_counts(c),
            "checks": totals.checks(c), "review": totals.review(c)}


def _saved(c) -> dict:
    return {k: totals.read(c, k).value for k in (*totals.AFTER_CHANGE, "review")}


def _norm(v: dict) -> dict:
    v = json.loads(json.dumps(v))
    v["disks"]["roots"] = sorted(map(tuple, v["disks"]["roots"]))
    v["checks"]["errors"] = sorted(json.dumps(r, sort_keys=True) for r in v["checks"]["errors"])
    for m, cats in v["method_counts"]["by_category"].items():
        v["method_counts"]["by_category"][m] = {k: x for k, x in cats.items() if x[0]}
    for r in v["disks"]["disks"]:
        r.pop("last_scan_at")
    v["dashboard"]["stats"].pop("built_at")
    v["dashboard"]["by_cat"] = sorted((r["category"], r["groups"], r["wasted"]) for r in v["dashboard"]["by_cat"])
    return v


def test_a_change_and_its_undo_move_the_totals_without_counting(unraid, conn, monkeypatch):
    m = unraid.mnt
    a, b = os.urandom(300_000), os.urandom(200_000)
    write(m / "disk1/Photos/keep/a.bin", a)
    write(m / "disk2/Photos/old/a copy.bin", a)
    write(m / "disk2/Photos/keep/a.bin", a)            # the same path on two disks, and a third copy
    write(m / "disk1/Photos/b.bin", b)
    write(m / "disk2/Photos/b.bin", b)                 # same path again
    write(m / "disk1/Photos/single.bin", os.urandom(150_000))
    db.set_settings(conn, {"shares": ["Photos"], "allow_changes": True})
    _job(unraid, db.enqueue_job(conn, "scan", None))
    assert _norm(_saved(conn)) == _norm(_fresh(conn))

    for gid in [r[0] for r in conn.execute("SELECT id FROM groups WHERE method = 'exact'")]:
        keep = conn.execute("SELECT MIN(gm.file_id) FROM group_members gm WHERE gm.group_id = ?", (gid,)).fetchone()[0]
        changes.mark_group(conn, gid, keep)
    aid = changes.create_removal(conn, m, "quarantine")
    jid = conn.execute("SELECT job_id FROM actions WHERE id = ?", (aid,)).fetchone()[0]
    with monkeypatch.context() as mp:
        for name in HEAVY:
            mp.setattr(queries, name, lambda *a, **k: (_ for _ in ()).throw(AssertionError("counted the index")))
        _job(unraid, jid)
    assert _norm(_saved(conn)) == _norm(_fresh(conn))
    assert totals.read(conn, "dashboard").job_type == "action"
    assert _saved(conn)["dashboard"]["stats"]["wasted"] == 0

    jid = changes.request_undo(conn, m, aid)
    with monkeypatch.context() as mp:
        for name in HEAVY:
            mp.setattr(queries, name, lambda *a, **k: (_ for _ in ()).throw(AssertionError("counted the index")))
        _job(unraid, jid)
    assert _norm(_saved(conn)) == _norm(_fresh(conn))
    assert _saved(conn)["dashboard"]["stats"]["wasted"] > 0


def test_without_saved_totals_a_change_counts_them_all(unraid, conn):
    m = unraid.mnt
    a = os.urandom(300_000)
    write(m / "disk1/Photos/a.bin", a)
    write(m / "disk2/Photos/a copy.bin", a)
    db.set_settings(conn, {"shares": ["Photos"], "allow_changes": True})
    _job(unraid, db.enqueue_job(conn, "scan", None))
    conn.execute("DELETE FROM summaries")
    gid = conn.execute("SELECT id FROM groups WHERE method = 'exact'").fetchone()[0]
    changes.mark_group(conn, gid, conn.execute("SELECT MIN(file_id) FROM group_members WHERE group_id = ?",
                                               (gid,)).fetchone()[0])
    aid = changes.create_removal(conn, m, "quarantine")
    _job(unraid, conn.execute("SELECT job_id FROM actions WHERE id = ?", (aid,)).fetchone()[0])
    assert _norm(_saved(conn)) == _norm(_fresh(conn))


def test_removing_the_other_version_of_a_photo_brings_its_exact_copies_back(unraid, conn, monkeypatch):
    """Exact copies that a same-photo group also holds count once on the
    Dashboard (queries.EFFECTIVE_GROUPS); when the other version goes, they
    count on their own again."""
    from tests.test_images import jpeg, photo

    m = unraid.mnt
    im = photo(9)
    canon = jpeg(im, exif={0x010F: "Canon"})
    write(m / "disk1/Photos/a.jpg", canon)
    write(m / "disk2/Photos/a2.jpg", canon)
    write(m / "disk2/Photos/b.jpeg", jpeg(im, exif={0x010F: "Sony", 0x0110: "A7"}))
    db.set_settings(conn, {"shares": ["Photos"], "allow_changes": True, "metadata": False})
    _job(unraid, db.enqueue_job(conn, "scan", None))
    assert conn.execute("SELECT COUNT(*) FROM groups WHERE method = 'image'").fetchone()[0] == 1
    before = _saved(conn)["dashboard"]["by_cat"]
    sony = conn.execute("SELECT id FROM files WHERE name = 'b.jpeg'").fetchone()[0]
    keep = conn.execute("SELECT id FROM files WHERE name = 'a.jpg'").fetchone()[0]
    changes.mark_group(conn, conn.execute("SELECT id FROM groups WHERE method = 'image'").fetchone()[0], keep)
    aid = changes.create_removal(conn, m, "quarantine", file_ids=[sony])
    jid = conn.execute("SELECT job_id FROM actions WHERE id = ?", (aid,)).fetchone()[0]
    with monkeypatch.context() as mp:
        for name in HEAVY:
            mp.setattr(queries, name, lambda *a, **k: (_ for _ in ()).throw(AssertionError("counted the index")))
        _job(unraid, jid)
    assert conn.execute("SELECT COUNT(*) FROM groups WHERE method = 'image'").fetchone()[0] == 0
    assert _norm(_saved(conn)) == _norm(_fresh(conn))
    assert _saved(conn)["dashboard"]["by_cat"] != before
    jid = changes.request_undo(conn, m, aid)
    with monkeypatch.context() as mp:
        for name in HEAVY:
            mp.setattr(queries, name, lambda *a, **k: (_ for _ in ()).throw(AssertionError("counted the index")))
        _job(unraid, jid)
    assert conn.execute("SELECT COUNT(*) FROM groups WHERE method = 'image'").fetchone()[0] == 1
    assert _norm(_saved(conn)) == _norm(_fresh(conn))


def test_removing_what_review_chose_keeps_the_review_counts_true(unraid, conn, photos, monkeypatch):  # noqa: F811
    from deedoop import similar
    from deedoop.engine import similar_threshold

    db.set_settings(conn, {"allow_changes": True})
    _job(unraid, db.enqueue_job(conn, "scan", None))
    t = similar_threshold(db.get_settings(conn))
    p = conn.execute(f"SELECT a, b FROM ({similar.PAIRS_WITH_DECISION}) LIMIT 1", {"t": t}).fetchone()
    assert similar.decide(conn, p[0], p[1], "keep_a")
    _job(unraid, db.enqueue_job(conn, "recount", None))
    assert changes.mark_reviewed(conn, t) == 1
    aid = changes.create_removal(conn, unraid.mnt, "quarantine")
    with monkeypatch.context() as mp:
        for name in HEAVY:
            mp.setattr(queries, name, lambda *a, **k: (_ for _ in ()).throw(AssertionError("counted the index")))
        mp.setattr(similar, "counts", lambda *a, **k: (_ for _ in ()).throw(AssertionError("counted every pair")))
        _job(unraid, conn.execute("SELECT job_id FROM actions WHERE id = ?", (aid,)).fetchone()[0])
    assert _norm(_saved(conn)) == _norm(_fresh(conn))
    assert _saved(conn)["review"]["removals"]["similar"] == 0


def _music(v: dict) -> dict:
    return {rid: {a: [x[0], x[1], round(x[2], 3), x[3], dict(sorted(x[4].items()))] for a, x in sorted(artists.items())}
            for rid, artists in sorted(v.items()) if artists}


def test_a_change_and_its_undo_move_the_music_view_without_counting(unraid, conn, monkeypatch):
    """The music view's artists (a share's songs, read once by a job: 400 s
    cold for 460,000 songs) follow a change and its undo: the removed copy
    leaves its artist, and the copy kept is no longer a duplicate."""
    m = unraid.mnt
    a, b = os.urandom(300_000), os.urandom(200_000)
    write(m / "disk1/Music/Lanterns/One/01.flac", a)
    write(m / "disk2/Music/old/01 copy.flac", a)
    write(m / "disk1/Music/Tidewater/02.flac", b)
    write(m / "disk2/Music/Tidewater/02.bak", b)           # a copy the audio scanner does not read
    write(m / "disk1/Music/Tidewater/03.flac", os.urandom(100_000))
    (m / "user/Music").mkdir()
    db.set_settings(conn, {"shares": ["Music"], "allow_changes": True})
    _job(unraid, db.enqueue_job(conn, "scan", None))
    conn.execute("DELETE FROM av")
    tags = {"01.flac": ("Lanterns", "One"), "01 copy.flac": ("Lanterns", "One"), "02.flac": ("Tidewater", None),
            "03.flac": ("Tidewater", "Low")}
    for fid, name in conn.execute("SELECT id, name FROM files").fetchall():
        if name in tags:
            conn.execute("INSERT INTO av(file_id, kind, artist, album, duration, probed_at) VALUES (?, 'audio', ?, ?, 60, 0)",
                         (fid, *tags[name]))
    totals.refresh(conn, "scan", None, ["music"])
    before = _music(totals.read(conn, "music").value)
    assert sum(x[3] for artists in before.values() for x in artists.values()) == 3   # 01, 01 copy and 02

    for gid in [r[0] for r in conn.execute("SELECT id FROM groups WHERE method = 'exact'")]:
        keep = conn.execute("SELECT MIN(gm.file_id) FROM group_members gm WHERE gm.group_id = ?", (gid,)).fetchone()[0]
        changes.mark_group(conn, gid, keep)
    aid = changes.create_removal(conn, m, "quarantine")
    jid = conn.execute("SELECT job_id FROM actions WHERE id = ?", (aid,)).fetchone()[0]
    with monkeypatch.context() as mp:
        mp.setattr(queries, "music_totals", lambda *a, **k: (_ for _ in ()).throw(AssertionError("counted songs")))
        _job(unraid, jid)
    after = _music(totals.read(conn, "music").value)
    assert after == _music(queries.music_totals(conn))
    assert after != before and sum(x[3] for artists in after.values() for x in artists.values()) == 0

    jid = changes.request_undo(conn, m, aid)
    with monkeypatch.context() as mp:
        mp.setattr(queries, "music_totals", lambda *a, **k: (_ for _ in ()).throw(AssertionError("counted songs")))
        _job(unraid, jid)
    assert _music(totals.read(conn, "music").value) == _music(queries.music_totals(conn)) == before
