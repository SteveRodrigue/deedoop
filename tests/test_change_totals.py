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


def test_reconciled_items_keep_change_totals_accurate(unraid, conn, monkeypatch):
    from pathlib import Path

    m = unraid.mnt
    a, b = os.urandom(300_000), os.urandom(200_000)
    write(m / "disk1/Photos/a.bin", a)
    write(m / "disk2/Photos/a copy.bin", a)
    write(m / "disk1/Photos/b.bin", b)
    write(m / "disk2/Photos/b copy.bin", b)
    db.set_settings(conn, {"shares": ["Photos"], "allow_changes": True})
    _job(unraid, db.enqueue_job(conn, "scan", None))

    # 1) run_action with one item interrupted (already moved on disk, still 'running' in journal)
    for gid in [r[0] for r in conn.execute("SELECT id FROM groups WHERE method = 'exact'")]:
        keep = conn.execute("SELECT MIN(gm.file_id) FROM group_members gm WHERE gm.group_id = ?", (gid,)).fetchone()[0]
        changes.mark_group(conn, gid, keep)
    aid = changes.create_removal(conn, m, "quarantine")
    it0 = changes.action_items(conn, aid)[0][0]
    conn.execute("UPDATE action_items SET status = 'running' WHERE action_id = ? AND seq = ?", (aid, it0["seq"]))
    Path(it0["dst_path"]).parent.mkdir(parents=True, exist_ok=True)
    os.rename(it0["src_path"], it0["dst_path"])

    jid = conn.execute("SELECT job_id FROM actions WHERE id = ?", (aid,)).fetchone()[0]
    with monkeypatch.context() as mp:
        for name in HEAVY:
            mp.setattr(queries, name, lambda *a, **k: (_ for _ in ()).throw(AssertionError("counted the index")))
        _job(unraid, jid)
    assert _norm(_saved(conn)) == _norm(_fresh(conn))
    assert _saved(conn)["dashboard"]["stats"]["wasted"] == 0

    # 2) run_undo with ctx.seqs on seq 0 while seq 1 was left 'running' (moved on disk) and reconciled to 'done'
    jid_undo0 = changes.request_undo(conn, m, aid, [0])
    _job(unraid, jid_undo0)
    assert _norm(_saved(conn)) == _norm(_fresh(conn))

    # Mark seq 1 as 'running' again (moved back to quarantine on disk) and restore only seq 0
    it1 = changes.action_items(conn, aid)[0][1]
    assert it1["status"] == "done"
    # Undo seq 1 cleanly first, then re-create a 2-item action with seq 1 left 'running' after disk move
    _job(unraid, changes.request_undo(conn, m, aid))
    assert _norm(_saved(conn)) == _norm(_fresh(conn))

    for gid in [r[0] for r in conn.execute("SELECT id FROM groups WHERE method = 'exact'")]:
        keep = conn.execute("SELECT MIN(gm.file_id) FROM group_members gm WHERE gm.group_id = ?", (gid,)).fetchone()[0]
        changes.mark_group(conn, gid, keep)
    aid2 = changes.create_removal(conn, m, "quarantine")
    items2 = changes.action_items(conn, aid2)[0]
    # seq 0 is done, seq 1 is 'running' with file already moved to quarantine
    conn.execute("UPDATE action_items SET status = 'done' WHERE action_id = ? AND seq = ?", (aid2, items2[0]["seq"]))
    Path(items2[0]["dst_path"]).parent.mkdir(parents=True, exist_ok=True)
    os.rename(items2[0]["src_path"], items2[0]["dst_path"])
    conn.execute("UPDATE files SET state = 'gone' WHERE id = ?", (items2[0]["file_id"],))
    conn.execute("UPDATE action_items SET status = 'running' WHERE action_id = ? AND seq = ?", (aid2, items2[1]["seq"]))
    Path(items2[1]["dst_path"]).parent.mkdir(parents=True, exist_ok=True)
    os.rename(items2[1]["src_path"], items2[1]["dst_path"])
    conn.execute("UPDATE actions SET state = 'stopped', finished_at = 1 WHERE id = ?", (aid2,))
    conn.execute("UPDATE jobs SET state = 'stopped' WHERE id = (SELECT job_id FROM actions WHERE id = ?)", (aid2,))
    # Refresh totals to match current DB (seq 0 done, seq 1 still present in files) before partial undo
    totals.refresh(conn, "recount", None)

    jid_undo1 = changes.request_undo(conn, m, aid2, [items2[0]["seq"]])
    with monkeypatch.context() as mp:
        for name in HEAVY:
            mp.setattr(queries, name, lambda *a, **k: (_ for _ in ()).throw(AssertionError("counted the index")))
        _job(unraid, jid_undo1)
    assert _norm(_saved(conn)) == _norm(_fresh(conn))

    # 3) run_purge with a 'running' item reconciled to 'done' updates totals too
    _job(unraid, changes.request_undo(conn, m, aid2))
    assert _norm(_saved(conn)) == _norm(_fresh(conn))
    for gid in [r[0] for r in conn.execute("SELECT id FROM groups WHERE method = 'exact'")]:
        keep = conn.execute("SELECT MIN(gm.file_id) FROM group_members gm WHERE gm.group_id = ?", (gid,)).fetchone()[0]
        changes.mark_group(conn, gid, keep)
    aid3 = changes.create_removal(conn, m, "quarantine")
    it3 = changes.action_items(conn, aid3)[0][0]
    conn.execute("UPDATE action_items SET status = 'running' WHERE action_id = ? AND seq = ?", (aid3, it3["seq"]))
    Path(it3["dst_path"]).parent.mkdir(parents=True, exist_ok=True)
    os.rename(it3["src_path"], it3["dst_path"])
    conn.execute("UPDATE actions SET state = 'done', finished_at = 1 WHERE id = ?", (aid3,))
    conn.execute("UPDATE jobs SET state = 'done' WHERE id = (SELECT job_id FROM actions WHERE id = ?)", (aid3,))
    _job(unraid, changes.request_purge(conn, m, aid3))
    assert _norm(_saved(conn)) == _norm(_fresh(conn))
