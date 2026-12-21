import os
import re
import time
from pathlib import Path

import pytest

from deedoop import changes, db, plans, queries
from deedoop.control import Control, Status
from deedoop.discovery import add_custom_root
from tests.conftest import scan, write
from tests.test_similar import photos  # noqa: F401  (fixture)

DATA = os.urandom(300_000)


def run(cfg, aid, fn=changes.run_action):
    return fn(changes.RunContext(cfg.db_path, cfg.mnt, aid, Control(), Status()))


def fid(conn, name, dir_like="%"):
    return conn.execute("SELECT id FROM files WHERE name = ? AND dir LIKE ? AND container_id = 0",
                        (name, dir_like)).fetchone()[0]


def loose(conn, gid):
    """The loose copies a Duplicates page lists for a group."""
    return {r[0] for r in conn.execute("SELECT gm.file_id FROM group_members gm JOIN files f ON f.id = gm.file_id "
                                       "WHERE gm.group_id = ? AND f.container_id = 0", (gid,))}


def exact_groups(conn):
    return conn.execute("SELECT COUNT(*) FROM groups WHERE method = 'exact'").fetchone()[0]


@pytest.fixture
def dups(unraid, conn):
    m = unraid.mnt
    write(m / "disk1/Photos/keep/a.bin", DATA)
    write(m / "disk2/Photos/old/a copy.bin", DATA)
    db.set_settings(conn, {"shares": ["Photos"]})
    scan(unraid)
    return m


def allow(conn, **kw):
    db.set_settings(conn, {"allow_changes": True, **kw})


def test_gate_is_closed_by_default(unraid, conn, dups):
    g = changes.gate(conn, unraid.mnt)
    assert g["writable"] and not g["allowed"] and not g["open"]
    gid = conn.execute("SELECT id FROM groups WHERE method = 'exact'").fetchone()[0]
    assert changes.mark_group(conn, gid, fid(conn, "a.bin")) == 1  # marking is allowed: it changes nothing
    with pytest.raises(changes.ChangeError, match="turned off"):
        changes.create_removal(conn, unraid.mnt, "quarantine")
    allow(conn)
    with pytest.raises(changes.ChangeError, match="Direct delete"):
        changes.create_removal(conn, unraid.mnt, "delete")


def test_quarantine_undo_and_purge(unraid, conn, dups):
    m = dups
    allow(conn)
    gid = conn.execute("SELECT id FROM groups WHERE method = 'exact'").fetchone()[0]
    keep = fid(conn, "a.bin")
    assert changes.mark_group(conn, gid, keep) == 1
    assert changes.marks_summary(conn)["bytes"] == len(DATA)
    aid = changes.create_removal(conn, m, "quarantine")
    assert changes.marks_summary(conn)["files"] == 0  # the marks became the action
    res = run(unraid, aid)
    assert res["done"] == 1
    q = m / f"disk2/Photos/.deedoop-quarantine/{aid}/old/a copy.bin"
    assert q.read_bytes() == DATA and not (m / "disk2/Photos/old/a copy.bin").exists()
    assert (m / "disk1/Photos/keep/a.bin").read_bytes() == DATA
    assert exact_groups(conn) == 0
    scan(unraid)  # the quarantine is never indexed
    assert exact_groups(conn) == 0
    assert conn.execute("SELECT COUNT(*) FROM files WHERE dir LIKE '%deedoop-quarantine%'").fetchone()[0] == 0

    a = changes.get_action(conn, aid)
    assert a["can_undo"] and a["quarantined"] == 1
    assert run(unraid, aid, changes.run_undo) == {"undone": 1, "failed": 0}
    assert (m / "disk2/Photos/old/a copy.bin").read_bytes() == DATA and not q.exists()
    assert changes.get_action(conn, aid)["state"] == "undone"
    assert exact_groups(conn) == 1

    # again, then empty the quarantine for good
    changes.mark_group(conn, conn.execute("SELECT id FROM groups WHERE method = 'exact'").fetchone()[0], keep)
    aid = changes.create_removal(conn, m, "quarantine")
    run(unraid, aid)
    run(unraid, aid, changes.run_purge)
    assert not (m / "disk2/Photos/.deedoop-quarantine").exists()
    assert changes.get_action(conn, aid)["can_undo"] is False


def test_every_file_is_checked_again(unraid, conn, dups):
    m = dups
    allow(conn, paranoid_checks=True)
    write(m / "disk1/Photos/b.bin", DATA[:200_000])
    write(m / "disk2/Photos/b.bin", DATA[:200_000])
    write(m / "disk1/Photos/c.bin", DATA[:100_000])
    write(m / "disk2/Photos/c.bin", DATA[:100_000])
    scan(unraid)
    changes.mark_groups(conn, [g["id"] for g in conn.execute("SELECT id FROM groups WHERE method = 'exact'")],
                        "path", "/disk1/")
    assert changes.marks_summary(conn)["files"] == 0  # user paths never contain the disk
    n = changes.mark_groups(conn, [g["id"] for g in conn.execute("SELECT id FROM groups WHERE method = 'exact'")],
                            "shortest")["files"]
    assert n == 3
    # after the scan: one removal candidate changed, one kept copy vanished, one pair differs but looks the same
    marks = {r["user"].rsplit("/", 1)[1]: r for r in changes.marked(conn)}
    changed = marks["b.bin"]["path"]
    write(Path(changed), DATA[:200_000] + b"x")
    os.unlink(marks["c.bin"]["keep_path"])
    forged = marks["a copy.bin"]["path"] if "a copy.bin" in marks else marks["a.bin"]["path"]
    st = os.stat(forged)
    write(Path(forged), os.urandom(len(DATA)))
    os.utime(forged, ns=(st.st_atime_ns, st.st_mtime_ns))  # same size and time, other content
    aid = changes.create_removal(conn, m, "quarantine")
    res = run(unraid, aid)
    # The quarantine is a rename: the forged pair (same size and date) moves,
    # and its content is checked when the quarantine is emptied (below).
    assert res["done"] == 1 and res["skipped"] == 2
    notes = {i["note"] for i in changes.action_items(conn, aid)[0] if i["status"] == "skipped"}
    assert notes == {"the file changed since the last scan", "the copy to keep: the file is no longer there"}
    assert Path(changed).exists() and not Path(forged).exists()
    q = next(i["dst_path"] for i in changes.action_items(conn, aid)[0] if i["status"] == "done")

    # Paranoid mode: emptying the quarantine reads both copies; they differ, so the file is kept back.
    assert run(unraid, aid, changes.run_purge) == {"purged": 0, "kept": 1}
    assert Path(q).exists()
    item = next(i for i in changes.action_items(conn, aid)[0] if i["status"] == "done")
    assert item["note"] == changes.KEPT_BACK + "the two copies are no longer identical"
    a = changes.get_action(conn, aid)
    assert a["kept_back"] == 1 and a["purged_at"] is None and a["quarantined"] == 1
    conn.execute("UPDATE actions SET finished_at = 0 WHERE id = ?", (aid,))
    assert changes.enqueue_due_purges(conn, 30) == 0  # never emptied by itself
    assert run(unraid, aid, changes.run_undo)["undone"] == 1
    assert Path(forged).exists() and not Path(q).exists()


def test_paranoid_mode_reads_both_copies_before_a_delete(unraid, conn, dups):
    m = dups
    allow(conn, allow_direct_delete=True, paranoid_checks=True)
    gid = conn.execute("SELECT id FROM groups WHERE method = 'exact'").fetchone()[0]
    changes.mark_group(conn, gid, fid(conn, "a.bin"))
    forged = m / "disk2/Photos/old/a copy.bin"
    st = os.stat(forged)
    write(forged, os.urandom(len(DATA)))
    os.utime(forged, ns=(st.st_atime_ns, st.st_mtime_ns))  # same size and time, other content
    aid = changes.create_removal(conn, m, "delete")
    res = run(unraid, aid)
    assert res.get("done", 0) == 0 and res["skipped"] == 1
    assert changes.action_items(conn, aid)[0][0]["note"] == "the two copies are no longer identical"
    assert forged.exists()


def test_quarantine_moves_without_reading_the_files(unraid, conn, dups, monkeypatch):
    """A large 3.1 GB videos took about a minute each: both copies were read
    again before the rename. The move reads nothing; emptying the quarantine
    reads both, shows how far it got, then deletes."""
    m = dups
    allow(conn)
    gid = conn.execute("SELECT id FROM groups WHERE method = 'exact'").fetchone()[0]
    changes.mark_group(conn, gid, fid(conn, "a.bin"))
    aid = changes.create_removal(conn, m, "quarantine")

    def no_reading(*a, **kw):
        raise AssertionError("a quarantine move must not read the file")

    monkeypatch.setattr(changes, "full_hash", no_reading)
    assert run(unraid, aid)["done"] == 1
    q = m / f"disk2/Photos/.deedoop-quarantine/{aid}/old/a copy.bin"
    assert q.read_bytes() == DATA
    monkeypatch.undo()
    allow(conn, paranoid_checks=True)  # Setup's paranoid mode: emptying reads both copies, with progress

    steps = []
    status = Status()
    real_set = status.set

    def spy(**kw):
        if kw.get("step"):
            steps.append(kw["step"])
        real_set(**kw)

    status.set = spy
    assert changes.run_purge(changes.RunContext(unraid.db_path, m, aid, Control(), status)) == {"purged": 1}
    assert not q.exists() and (m / "disk1/Photos/keep/a.bin").read_bytes() == DATA
    assert steps and steps[-1].startswith("reading both copies again: 600.0 KB of 600.0 KB")


def test_without_paranoid_mode_nothing_is_read_again(unraid, conn, dups, monkeypatch):
    """2026-12-07: a file that was hashed, then quarantined, is safe
    to delete. Off by default, the re-read is skipped for a delete and when the
    quarantine is emptied; a kept copy that changed or vanished still stops it."""
    m = dups
    allow(conn, allow_direct_delete=True)
    assert db.get_settings(conn)["paranoid_checks"] is False

    def no_reading(*a, **kw):
        raise AssertionError("nothing is read again without paranoid mode")

    monkeypatch.setattr(changes, "full_hash", no_reading)
    gid = conn.execute("SELECT id FROM groups WHERE method = 'exact'").fetchone()[0]
    keep = m / "disk1/Photos/keep/a.bin"
    changes.mark_group(conn, gid, fid(conn, "a.bin"))
    aid = changes.create_removal(conn, m, "quarantine")
    assert run(unraid, aid)["done"] == 1
    q = m / f"disk2/Photos/.deedoop-quarantine/{aid}/old/a copy.bin"
    os.utime(keep, ns=(0, 10**18))  # the kept copy changed after the move: kept back
    assert run(unraid, aid, changes.run_purge) == {"purged": 0, "kept": 1}
    assert q.exists()
    item = changes.action_items(conn, aid)[0][0]
    assert item["note"] == changes.KEPT_BACK + "the copy you kept: the file changed since the last scan"
    run(unraid, aid, changes.run_undo)

    scan(unraid)
    gid = conn.execute("SELECT id FROM groups WHERE method = 'exact'").fetchone()[0]
    changes.mark_group(conn, gid, fid(conn, "a.bin"))
    aid = changes.create_removal(conn, m, "quarantine")
    run(unraid, aid)
    assert run(unraid, aid, changes.run_purge) == {"purged": 1}
    assert not q.exists() and keep.read_bytes() == DATA

    write(m / "disk2/Photos/again.bin", DATA)
    scan(unraid)
    gid = conn.execute("SELECT id FROM groups WHERE method = 'exact'").fetchone()[0]
    changes.mark_group(conn, gid, fid(conn, "a.bin"))
    aid = changes.create_removal(conn, m, "delete")
    assert run(unraid, aid)["done"] == 1 and not (m / "disk2/Photos/again.bin").exists()


def test_emptying_finds_a_kept_copy_that_organize_moved(unraid, conn, dups):
    m = dups
    allow(conn)
    keep = fid(conn, "a.bin")
    gid = conn.execute("SELECT id FROM groups WHERE method = 'exact'").fetchone()[0]
    changes.mark_group(conn, gid, keep)
    aid = changes.create_removal(conn, m, "quarantine")
    run(unraid, aid)
    new = m / "disk1/Photos/sorted/a.bin"
    new.parent.mkdir(parents=True)
    os.rename(m / "disk1/Photos/keep/a.bin", new)
    changes._index_moved(conn, keep, str(new))
    assert run(unraid, aid, changes.run_purge) == {"purged": 1}
    assert new.read_bytes() == DATA


def test_hardlink_and_direct_delete(unraid, conn, dups):
    m = dups
    allow(conn, allow_direct_delete=True)
    write(m / "disk1/Photos/again/a.bin", DATA)  # a second copy on disk1, same disk as the keeper
    scan(unraid)
    gid = conn.execute("SELECT id FROM groups WHERE method = 'exact'").fetchone()[0]
    changes.mark_group(conn, gid, fid(conn, "a.bin", "keep"))
    aid = changes.create_removal(conn, m, "hardlink")
    res = run(unraid, aid)
    assert res["done"] == 2  # the fake disks share one filesystem here; on Unraid disk2 is skipped
    k, h = os.stat(m / "disk1/Photos/keep/a.bin"), os.stat(m / "disk1/Photos/again/a.bin")
    assert (k.st_dev, k.st_ino) == (h.st_dev, h.st_ino)
    run(unraid, aid, changes.run_undo)
    h = os.stat(m / "disk1/Photos/again/a.bin")
    assert h.st_ino != k.st_ino and (m / "disk1/Photos/again/a.bin").read_bytes() == DATA

    scan(unraid)
    gid = conn.execute("SELECT id FROM groups WHERE method = 'exact'").fetchone()[0]
    changes.mark_group(conn, gid, fid(conn, "a.bin", "keep"))
    aid = changes.create_removal(conn, m, "delete")
    assert run(unraid, aid)["done"] == 2
    assert not (m / "disk2/Photos/old/a copy.bin").exists() and not (m / "disk1/Photos/again/a.bin").exists()
    assert not changes.get_action(conn, aid)["can_undo"]
    assert (m / "disk1/Photos/keep/a.bin").read_bytes() == DATA


def test_apply_plan_and_undo(unraid, conn):
    m = unraid.mnt
    for d in ("disk2/Backups", "user/Backups"):
        (m / d).mkdir(parents=True, exist_ok=True)
    write(m / "disk2/Backups/phone/a.jpg", b"a" * 5000)
    write(m / "disks/usb/Backup/e.jpg", b"e" * 3000)
    db.set_settings(conn, {"shares": ["Photos", "Backups"]})
    add_custom_root(conn, m, str(m / "disks/usb/Backup"))
    scan(unraid)
    rule = plans.Rule("Photos/{year}/{name}", fallback="mtime")
    pids = []
    for loc in ("share:Backups", f"root:{conn.execute('SELECT id FROM roots WHERE share IS NULL').fetchone()[0]}"):
        rows = queries.selection(conn, queries.BrowseFilter(loc=loc))
        pids.append(plans.save(conn, loc, rule, {"loc": loc}, plans.preview(conn, m, rows, rule)))
    year = time.localtime().tm_year
    with pytest.raises(changes.ChangeError):
        changes.create_move(conn, m, pids[0])  # changes are off
    allow(conn)

    aid = changes.create_move(conn, m, pids[0])
    assert run(unraid, aid)["done"] == 1
    moved = m / f"disk2/Photos/{year}/a.jpg"  # same disk: a rename
    assert moved.read_bytes() == b"a" * 5000 and not (m / "disk2/Backups/phone/a.jpg").exists()
    f = conn.execute("SELECT f.dir, f.name, r.share FROM files f JOIN roots r ON r.id = f.root_id "
                     "WHERE f.name = 'a.jpg'").fetchone()
    assert (f["share"], f["dir"]) == ("Photos", str(year))
    assert plans.get_plan(conn, pids[0])["stale"] == 0  # the plan is checked again after it runs
    run(unraid, aid, changes.run_undo)
    assert (m / "disk2/Backups/phone/a.jpg").exists() and not (m / f"disk2/Photos/{year}").exists()

    aid = changes.create_move(conn, m, pids[1])  # another device: copied, checked, original quarantined
    assert run(unraid, aid)["done"] == 1
    # Onto a writable disk that holds the share, never through /mnt/user (writable.py).
    assert (m / f"disk1/Photos/{year}/e.jpg").read_bytes() == b"e" * 3000
    assert not (m / f"user/Photos/{year}/e.jpg").exists()
    assert not (m / "disks/usb/Backup/e.jpg").exists()
    assert (m / f"disks/usb/Backup/.deedoop-quarantine/{aid}/e.jpg").exists()
    run(unraid, aid, changes.run_undo)
    assert (m / "disks/usb/Backup/e.jpg").exists() and not (m / f"disk1/Photos/{year}/e.jpg").exists()


def test_destination_taken_at_apply_time(unraid, conn):
    m = unraid.mnt
    for d in ("disk2/Backups", "user/Backups"):
        (m / d).mkdir(parents=True, exist_ok=True)
    write(m / "disk2/Backups/a.jpg", b"a" * 5000)
    db.set_settings(conn, {"shares": ["Photos", "Backups"]})
    scan(unraid)
    rule = plans.Rule("Photos/{name}")
    rows = queries.selection(conn, queries.BrowseFilter(loc="share:Backups"))
    pid = plans.save(conn, "x", rule, {}, plans.preview(conn, m, rows, rule))
    write(m / "disk1/Photos/a.jpg", b"other")  # appears after the plan; /mnt/user would show it
    write(m / "user/Photos/a.jpg", b"other")
    allow(conn)
    aid = changes.create_move(conn, m, pid)
    assert run(unraid, aid)["skipped"] == 1
    assert (m / "disk2/Backups/a.jpg").exists()


def test_pages(unraid, conn, dups):
    from tests.test_web import make_client

    with make_client(unraid) as client:
        r = client.get("/duplicates")
        assert "Keep the selected copy" in r.text and "read-only" in r.text
        gid = conn.execute("SELECT id FROM groups WHERE method = 'exact'").fetchone()[0]
        r = client.post("/marks/group", data={"group_id": gid, "keep": fid(conn, "a.bin"), "back": "/duplicates"})
        assert "1 marked for removal" in r.text and "Review and confirm" in r.text
        r = client.get("/changes")
        assert "Changes are off" in r.text and "a copy.bin" in r.text
        r = client.post("/changes/remove", data={"mode": "quarantine"})
        assert "turned off" in r.text
        r = client.post("/setup/changes", data={"allow_changes": "1", "quarantine_days": "7"})
        assert "writable</span>" in r.text and "changes allowed" in r.text
        assert 'name="paranoid_checks"' in r.text and not db.get_settings(conn)["paranoid_checks"]
        client.post("/setup/changes", data={"allow_changes": "1", "quarantine_days": "7", "paranoid_checks": "1"})
        assert db.get_settings(conn)["paranoid_checks"] is True
        client.post("/setup/changes", data={"allow_changes": "1", "quarantine_days": "7"})
        assert db.get_settings(conn)["paranoid_checks"] is False
        r = client.post("/changes/remove", data={"mode": "delete"})
        assert "Type DELETE" in r.text
        r = client.post("/changes/remove", data={"mode": "quarantine"})
        assert r.status_code == 200 and "Remove 1 copy" in r.text
        aid = conn.execute("SELECT id FROM actions").fetchone()[0]
        for _ in range(100):
            if changes.get_action(conn, aid)["state"] == "done":
                break
            time.sleep(0.1)
        r = client.get(f"/changes/{aid}")
        assert "Undo the whole change" in r.text and "Empty quarantine" in r.text
        r = client.post(f"/changes/{aid}/purge", data={})
        assert "Tick the box" in r.text
        assert client.get("/setup").status_code == 200




def test_review_decisions_become_marks(unraid, conn, photos):  # noqa: F811
    from deedoop import similar

    scan(unraid)
    pair = similar.queue(conn, 8)[0]
    similar.decide(conn, pair["a"], pair["b"], "keep_b")
    assert changes.review_removals(conn, 8) == [(pair["a"], pair["b"])]
    assert changes.mark_reviewed(conn, 8) == 1
    (r,) = changes.marked(conn)
    assert (r["file_id"], r["keep_id"], r["method"]) == (pair["a"], pair["b"], "similar")
    # bulk marking leaves similar groups to Review
    gids = [g["id"] for g in conn.execute("SELECT id FROM groups WHERE method = 'similar'")]
    assert changes.mark_groups(conn, gids, "suggested")["files"] == 0


# -- every copy: "Mark all for removal" and "Remove both" (v0.24.0) -----------------
# Found live: an old podcast stored twice that the user wants none of. Marking every
# copy has no kept copy to check against, so the Changes screen says so plainly
# and quarantine still lets it be undone.


def test_mark_all_removes_every_copy_and_can_be_undone(unraid, conn, dups):
    m = dups
    allow(conn)
    gid = conn.execute("SELECT id FROM groups WHERE method = 'exact'").fetchone()[0]
    assert changes.mark_group_all(conn, gid, loose(conn, gid)) == 2
    s = changes.marks_summary(conn)
    assert s["files"] == 2 and s["no_keep"] == 2 and s["no_keep_bytes"] == 2 * len(DATA)
    assert all(r["keep_id"] is None and r["ok"] for r in changes.marked(conn))
    aid = changes.create_removal(conn, m, "quarantine")
    assert run(unraid, aid)["done"] == 2
    assert not (m / "disk1/Photos/keep/a.bin").exists() and not (m / "disk2/Photos/old/a copy.bin").exists()
    assert (m / f"disk1/Photos/.deedoop-quarantine/{aid}/keep/a.bin").read_bytes() == DATA
    assert run(unraid, aid, changes.run_undo) == {"undone": 2, "failed": 0}
    assert (m / "disk1/Photos/keep/a.bin").read_bytes() == DATA
    assert (m / "disk2/Photos/old/a copy.bin").read_bytes() == DATA


def test_mark_all_still_checks_each_file_and_never_hardlinks(unraid, conn, dups):
    m = dups
    allow(conn)
    gid = conn.execute("SELECT id FROM groups WHERE method = 'exact'").fetchone()[0]
    changes.mark_group_all(conn, gid, loose(conn, gid))
    aid = changes.create_removal(conn, m, "hardlink")
    res = run(unraid, aid)
    assert res.get("skipped") == 2 and not res.get("done")
    items, _, _ = changes.action_items(conn, aid)
    assert all("nothing to link to" in i["note"] for i in items)
    assert (m / "disk1/Photos/keep/a.bin").exists() and (m / "disk2/Photos/old/a copy.bin").exists()
    # a file that changed since the scan is left alone, even with no copy kept
    changes.mark_group_all(conn, gid, loose(conn, gid))
    write(m / "disk2/Photos/old/a copy.bin", DATA + b"x")
    res = run(unraid, changes.create_removal(conn, m, "quarantine"))
    assert res["done"] == 1 and res["skipped"] == 1
    assert (m / "disk2/Photos/old/a copy.bin").read_bytes() == DATA + b"x"


def test_keeping_a_copy_replaces_mark_all(unraid, conn, dups):
    gid = conn.execute("SELECT id FROM groups WHERE method = 'exact'").fetchone()[0]
    changes.mark_group_all(conn, gid, loose(conn, gid))
    keep = fid(conn, "a.bin")
    assert changes.mark_group(conn, gid, keep) == 1
    (r,) = changes.marked(conn)
    assert r["keep_id"] == keep and changes.marks_summary(conn)["no_keep"] == 0


def test_a_copy_another_mark_keeps_is_not_removed_with_it(unraid, conn, dups):
    """X is marked with no copy kept; Z is marked keeping X. Removing both at
    once would leave Z with no kept copy, so Z waits."""
    allow(conn)
    x, z = fid(conn, "a.bin"), fid(conn, "a copy.bin")
    conn.execute("INSERT INTO marks(file_id, keep_id, method, marked_at) VALUES (?, NULL, 'exact', 0)", (x,))
    conn.execute("INSERT INTO marks(file_id, keep_id, method, marked_at) VALUES (?, ?, 'exact', 0)", (z, x))
    aid = changes.create_removal(conn, dups, "quarantine")
    assert [i["file_id"] for i in changes.action_items(conn, aid)[0]] == [x]


def test_mark_all_pages(unraid, conn, dups):
    from tests.test_web import make_client

    with make_client(unraid) as client:
        assert "Mark all for removal" in client.get("/duplicates").text
        gid = conn.execute("SELECT id FROM groups WHERE method = 'exact'").fetchone()[0]
        page = client.get("/duplicates").text
        files = re.search(rf'id="all-{gid}".*?name="files" value="([0-9,]*)"', page, re.S).group(1)
        assert {int(x) for x in files.split(",")} == loose(conn, gid)
        # issue #75: a group id that now names other copies marks nothing
        r = client.post(f"/marks/group/{gid}/all", data={"back": "/duplicates", "files": "1,2,999"})
        assert "This group changed" in r.text and not changes.marked(conn)
        assert client.post(f"/marks/group/{gid}/all", data={"files": "1;x"}).status_code == 422
        r = client.post(f"/marks/group/{gid}/all", data={"back": "/duplicates", "files": files})
        assert "2 marked for removal; no copy will be kept" in r.text and "no copy kept" in r.text
        r = client.get("/changes")
        assert "No copy will be kept of 2 files" in r.text and r.text.count("every copy is marked") == 2


def test_remove_both_in_review_marks_both_with_no_copy_kept(unraid, conn, photos):  # noqa: F811
    from deedoop import similar

    scan(unraid)
    pair = similar.queue(conn, 8)[0]
    assert similar.decide(conn, pair["a"], pair["b"], "remove_both")
    assert sorted(changes.review_removals(conn, 8)) == sorted([(pair["a"], None), (pair["b"], None)])
    assert changes.mark_reviewed(conn, 8) == 2
    assert {(r["file_id"], r["keep_id"]) for r in changes.marked(conn)} == {(pair["a"], None), (pair["b"], None)}
    assert changes.marks_summary(conn)["no_keep"] == 2


def test_remove_both_never_removes_a_copy_kept_elsewhere(unraid, conn, dups, monkeypatch):
    """"Remove both" on (x, y) while another decision keeps x over z: x stays."""
    x, y = fid(conn, "a.bin"), fid(conn, "a copy.bin")
    write(dups / "disk1/Photos/z.bin", DATA[:1000])
    scan(unraid)
    z = fid(conn, "z.bin")
    monkeypatch.setattr(changes, "all_review_removals",
                        lambda *a: [(x, None, "similar"), (y, None, "similar"), (z, x, "similar")])
    assert changes.mark_reviewed(conn, 8) == 2
    assert {(r["file_id"], r["keep_id"]) for r in changes.marked(conn)} == {(y, None), (z, x)}


def test_old_marks_survive_the_upgrade(tmp_path):
    path = tmp_path / "deedoop.db"
    db.init(path)
    c = db.connect(path)
    try:
        cols = {r["name"]: r for r in c.execute("PRAGMA table_info(marks)")}
        assert cols["keep_id"]["notnull"] == 0
        assert c.execute("SELECT 1 FROM sqlite_master WHERE name = 'marks_keep'").fetchone()
    finally:
        c.close()


# -- issue #64: a change still waiting in the queue keeps its kept copy ----------------


def test_a_waiting_change_keeps_its_kept_copy(unraid, conn, dups):
    """Remove B keeping A is queued (behind a scan, say). A later change that
    would remove A, with no copy kept, leaves A alone: B's change counts on it."""
    allow(conn)
    gid = conn.execute("SELECT id FROM groups WHERE method = 'exact'").fetchone()[0]
    keep, other = fid(conn, "a.bin"), fid(conn, "a copy.bin")
    changes.mark_group(conn, gid, keep)
    first = changes.create_removal(conn, dups, "quarantine")
    conn.execute("INSERT INTO marks(file_id, keep_id, method, marked_at) VALUES (?, NULL, 'exact', 0)", (keep,))
    with pytest.raises(changes.ChangeError, match="still waiting keeps this copy"):
        changes.create_removal(conn, dups, "quarantine")
    assert conn.execute("SELECT 1 FROM marks WHERE file_id = ?", (keep,)).fetchone()  # stays marked for later
    run(unraid, first)
    assert (dups / "disk1/Photos/keep/a.bin").exists()
    assert not (dups / "disk2/Photos/old/a copy.bin").exists()
    # once the first change is done, removing A is your call again (B is in quarantine)
    second = changes.create_removal(conn, dups, "quarantine")
    assert [i["file_id"] for i in changes.action_items(conn, second)[0]] == [keep]
    assert other


def test_a_waiting_change_that_removes_the_kept_copy_holds_the_other(unraid, conn, dups):
    """A is queued for removal with no copy kept; B, marked keeping A, waits."""
    allow(conn)
    keep, other = fid(conn, "a.bin"), fid(conn, "a copy.bin")
    conn.execute("INSERT INTO marks(file_id, keep_id, method, marked_at) VALUES (?, NULL, 'exact', 0)", (keep,))
    first = changes.create_removal(conn, dups, "quarantine")
    conn.execute("INSERT INTO marks(file_id, keep_id, method, marked_at) VALUES (?, ?, 'exact', 0)", (other, keep))
    with pytest.raises(changes.ChangeError, match="being removed by another change"):
        changes.create_removal(conn, dups, "quarantine")
    run(unraid, first)
    assert (dups / "disk2/Photos/old/a copy.bin").exists()


def test_two_waiting_changes_never_remove_every_copy(unraid, conn, dups):
    """Both changes were queued before this check existed (or around it): the
    one that runs second still sees the other and skips."""
    allow(conn)
    keep, other = fid(conn, "a.bin"), fid(conn, "a copy.bin")
    gid = conn.execute("SELECT id FROM groups WHERE method = 'exact'").fetchone()[0]
    changes.mark_group(conn, gid, keep)
    first = changes.create_removal(conn, dups, "quarantine")
    # a second change removing A with no copy kept, written straight into the journal
    with db.Tx(conn):
        aid = changes._new_action(conn, "remove", "quarantine", "Remove 1 copy")
        conn.execute("""INSERT INTO action_items(action_id, seq, file_id, keep_id, method, src_path, src_user, dst_path,
                        size, mtime_ns) SELECT ?, 0, f.id, NULL, 'exact', r.path || '/' || f.dir || '/' || f.name,
                        '', r.path || '/.deedoop-quarantine/' || ? || '/' || f.dir || '/' || f.name, f.size, f.mtime_ns
                        FROM files f JOIN roots r ON r.id = f.root_id WHERE f.id = ?""", (aid, aid, keep))
    run(unraid, first)   # its kept copy is being removed by the second: B stays
    run(unraid, aid)
    left = [p for p in (dups / "disk1/Photos/keep/a.bin", dups / "disk2/Photos/old/a copy.bin") if p.exists()]
    assert left == [dups / "disk2/Photos/old/a copy.bin"]
    assert other


# -- issue #68: a change whose process died is not left "running" ---------------------


def test_a_change_whose_process_died_gets_its_undo(unraid, conn, dups, monkeypatch):
    from deedoop import worker as worker_mod

    allow(conn)
    gid = conn.execute("SELECT id FROM groups WHERE method = 'exact'").fetchone()[0]
    changes.mark_group(conn, gid, fid(conn, "a.bin"))
    aid = changes.create_removal(conn, dups, "quarantine")
    real = changes.run_action

    def dies_before_its_end(ctx):
        # the files are moved, then the process is killed before run_action's last step
        monkeypatch.setattr(changes, "_finish", lambda *a, **k: (_ for _ in ()).throw(MemoryError()))
        try:
            real(ctx)
        finally:
            monkeypatch.undo()

    monkeypatch.setattr(worker_mod.changes, "run_action", dies_before_its_end)
    conn.execute("UPDATE jobs SET state = 'done' WHERE type = 'scan'")  # only the change is waiting
    assert worker_mod.Worker(unraid)._run_next()
    a = changes.get_action(conn, aid)
    assert a["state"] == "failed" and a["can_undo"]
    assert a["finished_at"] is not None


# -- issue #69: an item cut short between the disk and the journal ----------------------


def _interrupted(conn, aid, seq=0):
    conn.execute("UPDATE action_items SET status = 'running' WHERE action_id = ? AND seq = ?", (aid, seq))
    conn.execute("UPDATE actions SET state = 'running' WHERE id = ?", (aid,))
    return conn.execute("SELECT * FROM action_items WHERE action_id = ? AND seq = ?", (aid, seq)).fetchone()


def test_a_quarantine_move_cut_short_is_recorded_on_resume(unraid, conn, dups):
    allow(conn)
    gid = conn.execute("SELECT id FROM groups WHERE method = 'exact'").fetchone()[0]
    changes.mark_group(conn, gid, fid(conn, "a.bin"))
    aid = changes.create_removal(conn, dups, "quarantine")
    it = _interrupted(conn, aid)
    # the rename happened, the journal entry did not (a power cut)
    Path(it["dst_path"]).parent.mkdir(parents=True)
    os.rename(it["src_path"], it["dst_path"])
    run(unraid, aid)
    it = changes.action_items(conn, aid)[0][0]
    assert it["status"] == "done" and "interrupted" in it["note"]
    assert conn.execute("SELECT state FROM files WHERE id = ?", (it["file_id"],)).fetchone()[0] == "gone"
    run(unraid, aid, changes.run_undo)  # and it can be undone
    assert Path(it["src_path"]).exists()


def test_a_hardlink_cut_short_puts_the_original_back(unraid, conn, dups):
    m = dups
    write(m / "disk1/Photos/keep/b.bin", DATA)  # same disk as a.bin
    scan(unraid)
    allow(conn)
    gid = conn.execute("SELECT g.id FROM groups g JOIN group_members gm ON gm.group_id = g.id "
                       "WHERE gm.file_id = ?", (fid(conn, "b.bin"),)).fetchone()[0]
    changes.mark_group(conn, gid, fid(conn, "a.bin"))
    aid = changes.create_removal(conn, m, "hardlink", [fid(conn, "b.bin")])
    it = _interrupted(conn, aid)
    Path(it["dst_path"]).parent.mkdir(parents=True)
    os.rename(it["src_path"], it["dst_path"])  # moved to the quarantine, the link never made
    run(unraid, aid, changes.run_undo)
    assert (m / "disk1/Photos/keep/b.bin").read_bytes() == DATA
    it = changes.action_items(conn, aid)[0][0]
    assert it["status"] == "skipped" and "put back" in it["note"]


def test_a_journal_entry_comes_before_the_disk(unraid, conn, dups, monkeypatch):
    """When the file is moved, its item already says 'running'."""
    allow(conn)
    gid = conn.execute("SELECT id FROM groups WHERE method = 'exact'").fetchone()[0]
    changes.mark_group(conn, gid, fid(conn, "a.bin"))
    aid = changes.create_removal(conn, dups, "quarantine")
    seen = []
    real = changes._rename_noclobber

    def spy(src, dst):
        c = db.connect(unraid.db_path)
        seen.append(c.execute("SELECT status FROM action_items WHERE action_id = ?", (aid,)).fetchone()[0])
        c.close()
        real(src, dst)

    monkeypatch.setattr(changes, "_rename_noclobber", spy)
    run(unraid, aid)
    assert seen == ["running"]


# -- issue #76: a change works out only what it touched ------------------------------


def test_a_change_rebuilds_only_the_groups_it_touched(unraid, conn, dups):
    m = dups
    other = os.urandom(300_000)
    write(m / "disk1/Photos/keep/b.bin", other)
    write(m / "disk2/Photos/old/b copy.bin", other)
    scan(unraid)
    allow(conn)
    groups = {r["key"]: r["id"] for r in conn.execute("SELECT id, key FROM groups WHERE method = 'exact'")}
    assert len(groups) == 2
    a_gid = conn.execute("SELECT g.id FROM groups g JOIN group_members gm ON gm.group_id = g.id "
                         "WHERE gm.file_id = ?", (fid(conn, "a.bin"),)).fetchone()[0]
    changes.mark_group(conn, a_gid, fid(conn, "a.bin"))
    conn.execute("UPDATE groups SET built_at = 0")
    run(unraid, changes.create_removal(conn, m, "quarantine"))
    after = {r["key"]: r["built_at"] for r in conn.execute("SELECT key, built_at FROM groups WHERE method = 'exact'")}
    untouched = next(k for k, v in groups.items() if v != a_gid)
    assert after == {untouched: 0}  # the other group was left as it was, not rebuilt
    from deedoop.engine import regroup

    regroup(conn, db.get_settings(conn), pairs=False)  # a full rebuild agrees
    assert {r["key"] for r in conn.execute("SELECT key FROM groups WHERE method = 'exact'")} == {untouched}


# -- issue #77: coverage is worked out before the write lock is taken -----------------


def test_coverage_reads_outside_the_write_transaction(unraid, conn, dups):
    from deedoop.archive_index import refresh_coverage
    from tests.test_archives import make_zip

    write(dups / "disk1/Photos/a.zip", make_zip({"x/a.bin": DATA}))
    db.set_settings(conn, {"archives_everywhere": True})
    scan(unraid)
    trace: list[str] = []
    conn.set_trace_callback(trace.append)
    refresh_coverage(conn, None)
    conn.set_trace_callback(None)
    begin = next(i for i, s in enumerate(trace) if s.startswith("BEGIN IMMEDIATE"))
    end = next(i for i, s in enumerate(trace) if s == "COMMIT")
    inside = [s for s in trace[begin + 1:end]]
    assert inside and all(s.lstrip().startswith("UPDATE archives") for s in inside), inside
    assert any("SELECT m.size" in s for s in trace[:begin])


# -- issue #83: a container stop in the middle of a change ------------------------------


def test_a_change_cut_short_by_a_restart_and_dismissed_can_still_be_undone(unraid, conn, dups):
    from deedoop import restarts

    allow(conn)
    gid = conn.execute("SELECT id FROM groups WHERE method = 'exact'").fetchone()[0]
    changes.mark_group(conn, gid, fid(conn, "a.bin"))
    aid = changes.create_removal(conn, dups, "quarantine")
    it = _interrupted(conn, aid)
    conn.execute("UPDATE jobs SET state = 'running', started_at = 1 WHERE type = 'action'")
    Path(it["dst_path"]).parent.mkdir(parents=True)
    os.rename(it["src_path"], it["dst_path"])  # moved, then the container was stopped
    restarts.begin(conn, unraid.config_dir)
    [n] = restarts.open_notices(conn)
    restarts.dismiss(conn, n["id"])
    a = changes.get_action(conn, aid)
    assert a["state"] == "stopped" and a["can_undo"]
    run(unraid, aid, changes.run_undo)
    assert Path(it["src_path"]).read_bytes() == DATA


def test_a_change_interrupted_before_its_first_file_and_dismissed_is_not_left_queued(unraid, conn, dups):
    # Found live (2026-12-21): the restart came after the job started, before the
    # change touched a file, so the change itself was still 'queued'; Dismiss left
    # it "queued" for good with nothing running.
    from deedoop import restarts

    allow(conn)
    gid = conn.execute("SELECT id FROM groups WHERE method = 'exact'").fetchone()[0]
    changes.mark_group(conn, gid, fid(conn, "a.bin"))
    aid = changes.create_removal(conn, dups, "quarantine")
    conn.execute("UPDATE jobs SET state = 'running', started_at = 1 WHERE type = 'action'")
    restarts.begin(conn, unraid.config_dir)
    a = changes.get_action(conn, aid)
    assert a["state"] == "queued" and a["interrupted"] and not a["busy"]
    from tests.test_web import make_client

    with make_client(unraid) as client:  # the page says so, not a bare "queued"
        assert "Resume or Dismiss it on the Dashboard" in client.get(f"/changes/{aid}").text
    n = next(n for n in restarts.open_notices(conn) if n["job_id"])
    restarts.dismiss(conn, n["id"])
    a = changes.get_action(conn, aid)
    assert a["state"] == "stopped" and not a["interrupted"]


def test_settle_orphans_closes_a_change_whose_job_ended_without_telling_it(unraid, conn, dups):
    allow(conn)
    gid = conn.execute("SELECT id FROM groups WHERE method = 'exact'").fetchone()[0]
    changes.mark_group(conn, gid, fid(conn, "a.bin"))
    aid = changes.create_removal(conn, dups, "quarantine")
    assert changes.settle_orphans(conn) == []  # still queued with its job: left alone
    conn.execute("UPDATE jobs SET state = 'interrupted' WHERE type = 'action'")
    assert changes.settle_orphans(conn) == []  # waits for Resume or Dismiss
    conn.execute("UPDATE jobs SET state = 'stopped' WHERE type = 'action'")
    assert changes.settle_orphans(conn) == [aid]
    a = changes.get_action(conn, aid)
    assert a["state"] == "stopped" and a["finished_at"] and a["counts"] == {"pending": a["total"]}
    assert changes.settle_orphans(conn) == []  # nothing more to write


# -- issue #70: a file Undo could not put back is never purged by itself ------------------


def test_a_failed_undo_keeps_its_file_out_of_the_automatic_purge(unraid, conn, dups):
    from tests.test_web import make_client

    allow(conn)
    gid = conn.execute("SELECT id FROM groups WHERE method = 'exact'").fetchone()[0]
    changes.mark_group(conn, gid, fid(conn, "a.bin"))
    aid = changes.create_removal(conn, dups, "quarantine")
    run(unraid, aid)
    src = Path(changes.action_items(conn, aid)[0][0]["src_path"])
    write(src, b"a new file at the old path")
    run(unraid, aid, changes.run_undo)
    conn.execute("UPDATE actions SET finished_at = 1")  # long ago
    assert changes.enqueue_due_purges(conn, 30) == 0
    assert changes.get_action(conn, aid)["undo_failed"] == 1
    with make_client(unraid) as client:
        assert "could not be put back by Undo" in client.get(f"/changes/{aid}").text
        assert "undo failed" in client.get("/changes").text
    src.unlink()  # the way is clear: Undo works, and nothing is left to purge
    run(unraid, aid, changes.run_undo)
    assert src.read_bytes() == DATA and changes.enqueue_due_purges(conn, 30) == 0


# -- issue #71: a hardlink keeps what the index knows about the file ---------------------


def test_a_hardlinked_archive_is_not_read_again(unraid, conn, dups):
    from tests.test_archives import make_zip

    m = dups
    z = make_zip({"x/a.bin": DATA, "x/b.txt": b"b" * 1000})
    write(m / "disk1/Photos/keep/t.zip", z)
    write(m / "disk1/Photos/again/t.zip", z)
    db.set_settings(conn, {"archives_everywhere": True})
    scan(unraid)
    allow(conn)
    zid = fid(conn, "t.zip", "again")
    conn.execute("INSERT INTO media(file_id, width, height, extracted_at) VALUES (?, 1, 1, 0)", (zid,))
    conn.execute("INSERT INTO fingerprints(file_id, kind, value) VALUES (?, 'afp', x'01')", (zid,))
    before = conn.execute("SELECT indexed_at FROM archives WHERE file_id = ?", (zid,)).fetchone()[0]
    members = conn.execute("SELECT COUNT(*) FROM files WHERE container_id = ?", (zid,)).fetchone()[0]
    gid = conn.execute("SELECT g.id FROM groups g JOIN group_members gm ON gm.group_id = g.id "
                       "WHERE gm.file_id = ?", (zid,)).fetchone()[0]
    changes.mark_group(conn, gid, fid(conn, "t.zip", "keep"))
    assert run(unraid, changes.create_removal(conn, m, "hardlink"))["done"] == 1
    k = os.stat(m / "disk1/Photos/keep/t.zip")
    row = conn.execute("SELECT inode FROM files WHERE id = ?", (zid,)).fetchone()
    assert row["inode"] == k.st_ino
    for t in ("media", "fingerprints", "archives"):
        assert conn.execute(f"SELECT COUNT(*) FROM {t} WHERE file_id = ?", (zid,)).fetchone()[0] == 1, t
    assert conn.execute("SELECT COUNT(*) FROM files WHERE container_id = ?", (zid,)).fetchone()[0] == members == 2
    assert conn.execute("SELECT COUNT(*) FROM same_content").fetchone()[0] == 0
    scan(unraid)
    assert conn.execute("SELECT indexed_at FROM archives WHERE file_id = ?", (zid,)).fetchone()[0] == before
    # a file whose bytes changed still loses it all, as before
    conn.execute("UPDATE files SET size = size + 1 WHERE id = ?", (zid,))
    assert conn.execute("SELECT COUNT(*) FROM archives WHERE file_id = ?", (zid,)).fetchone()[0] == 0


# -- issue #79: the Changes page never checks every mark's folder itself -----------------
# Since 2026-12-06 it checks them in the page, from the marks first (it used to
# read every file of the index for 53 marks, in the background, for minutes),
# and past PREVIEW_MARKS not at all: the removal skips and lists them.


def test_the_changes_page_checks_the_marks_folders_from_the_marks(unraid, conn, dups, monkeypatch):
    from deedoop.web import app as app_mod
    from tests.test_web import make_client

    allow(conn)
    gid = conn.execute("SELECT id FROM groups WHERE method = 'exact'").fetchone()[0]
    changes.mark_group(conn, gid, fid(conn, "a.bin"))
    real = changes.removal_preview
    monkeypatch.setattr(changes, "removal_preview", lambda c, mnt, mode="quarantine": {
        **real(c, mnt, mode), "skipped": 1, "skips": {"a test reason": {"files": 1, "bytes": 5}}})
    plan = " ".join(r[3] for r in conn.execute(
        "EXPLAIN QUERY PLAN " + changes.MARKED_SQL + " WHERE f.state = 'present' AND f.container_id = 0"))
    assert plan.startswith("SCAN mk"), plan  # the marks first, never every file
    with make_client(unraid) as client:
        r = client.get("/changes")
        assert "a test reason" in r.text and "Remove 0 copies" in r.text
        assert "Working out" not in r.text and "Checking which" not in r.text
        monkeypatch.setattr(app_mod, "PREVIEW_MARKS", 0)
        monkeypatch.setattr(changes, "removal_preview", lambda *a, **k: pytest.fail("checked every folder"))
        r = client.get("/changes")
        assert "checked as the removal goes" in r.text and "Remove 1 copy" in r.text


# -- issue #73: Undo and emptying the quarantine never race --------------------------------


def test_undo_calls_off_a_queued_purge_and_nothing_is_queued_twice(unraid, conn, dups):
    allow(conn)
    gid = conn.execute("SELECT id FROM groups WHERE method = 'exact'").fetchone()[0]
    changes.mark_group(conn, gid, fid(conn, "a.bin"))
    aid = changes.create_removal(conn, dups, "quarantine")
    run(unraid, aid)
    conn.execute("UPDATE jobs SET state = 'done'")
    conn.execute("UPDATE actions SET finished_at = 1")
    assert changes.enqueue_due_purges(conn, 30) == 1  # day 30: the automatic purge is queued
    with pytest.raises(changes.ChangeError, match="emptying its quarantine"):
        changes.request_purge(conn, dups, aid)  # not twice
    undo = changes.request_undo(conn, dups, aid)  # and Undo, pressed now, wins
    purge = conn.execute("SELECT state, error FROM jobs WHERE type = 'purge'").fetchone()
    assert purge["state"] == "stopped" and "Undo" in purge["error"]
    with pytest.raises(changes.ChangeError, match="an Undo"):
        changes.request_undo(conn, dups, aid)
    with pytest.raises(changes.ChangeError, match="an Undo"):
        changes.request_purge(conn, dups, aid)
    assert changes.enqueue_due_purges(conn, 30) == 0  # not while the Undo waits
    conn.execute("UPDATE jobs SET state = 'running' WHERE id = ?", (undo,))
    assert changes.enqueue_due_purges(conn, 30) == 0


# -- issue #74: a checked copy goes when its original can't go to the quarantine -----------


def test_a_copy_is_removed_when_the_original_cannot_be_quarantined(unraid, conn, dups, monkeypatch):
    from deedoop.control import Control

    m = dups
    src, dst = m / "disk1/Photos/keep/a.bin", m / "disk1/Photos/elsewhere/new/a.bin"
    st = src.stat()
    q = m / "disk1/Photos/.deedoop-quarantine/99/keep/a.bin"
    item = {"src_path": str(src), "dst_path": str(dst), "dst_user": "", "size": st.st_size,
            "mtime_ns": st.st_mtime_ns, "note": "copy", "quarantine": str(q)}
    real = changes._rename_noclobber

    def fails_for_the_original(a, b):
        if a == str(src):
            raise changes.Skip("the quarantine is full")
        return real(a, b)

    monkeypatch.setattr(changes, "_rename_noclobber", fails_for_the_original)
    with pytest.raises(changes.Skip, match="quarantine is full"):
        changes._move(item, m, Control())
    assert src.read_bytes() == DATA  # the original stays
    assert not dst.exists() and not dst.parent.exists()  # and no copy is left behind
    assert not q.parent.exists()


# -- issue #82: marking by rule takes the write lock a batch at a time -------------------------


def test_marking_by_rule_goes_in_batches(unraid, conn, dups, monkeypatch):
    m = dups
    for i in range(5):
        data = os.urandom(2000)
        write(m / f"disk1/Photos/keep/{i}.bin", data)
        write(m / f"disk2/Photos/old/{i}.bin", data)
    scan(unraid)
    gids = [r[0] for r in conn.execute("SELECT id FROM groups WHERE method = 'exact'")]
    assert len(gids) == 6
    monkeypatch.setattr(changes, "MARK_BATCH", 2)
    trace: list[str] = []
    conn.set_trace_callback(trace.append)
    res = changes.mark_groups(conn, gids, "shortest")
    conn.set_trace_callback(None)
    assert res["files"] == 6 and res["groups"] == 6
    assert sum(s.startswith("BEGIN IMMEDIATE") for s in trace) == 3


def test_restore_selected_puts_back_only_the_ticked_files(unraid, conn, dups):
    m = dups
    allow(conn)
    gid = conn.execute("SELECT id FROM groups WHERE method = 'exact'").fetchone()[0]
    changes.mark_group_all(conn, gid, loose(conn, gid))
    aid = changes.create_removal(conn, m, "quarantine")
    assert run(unraid, aid)["done"] == 2
    conn.execute("UPDATE jobs SET state = 'done' WHERE type = 'action'")  # run here, not by the worker
    seq = conn.execute("SELECT seq FROM action_items WHERE action_id = ? AND src_path LIKE '%a copy.bin'",
                       (aid,)).fetchone()[0]
    with pytest.raises(changes.ChangeError, match="Tick"):
        changes.request_undo(conn, m, aid, [])
    with pytest.raises(changes.ChangeError, match="at most"):
        changes.request_undo(conn, m, aid, list(range(changes.MAX_RESTORE + 1)))
    jid = changes.request_undo(conn, m, aid, [seq, 9999])  # an unknown seq is dropped
    import json
    params = json.loads(conn.execute("SELECT params FROM jobs WHERE id = ?", (jid,)).fetchone()[0])
    assert params == {"action_id": aid, "seqs": [seq]}
    conn.execute("UPDATE jobs SET state = 'done' WHERE id = ?", (jid,))

    ctx = changes.RunContext(unraid.db_path, m, aid, Control(), Status(), seqs=(seq,))
    assert changes.run_undo(ctx) == {"undone": 1, "failed": 0}
    assert (m / "disk2/Photos/old/a copy.bin").read_bytes() == DATA
    assert not (m / "disk1/Photos/keep/a.bin").exists()  # the other file stays in quarantine
    assert (m / f"disk1/Photos/.deedoop-quarantine/{aid}/keep/a.bin").read_bytes() == DATA
    a = changes.get_action(conn, aid)
    assert a["state"] == "done" and a["quarantined"] == 1 and a["can_undo"]
    with pytest.raises(changes.ChangeError, match="already back"):
        changes.request_undo(conn, m, aid, [seq])

    # the rest with the whole Undo
    assert run(unraid, aid, changes.run_undo) == {"undone": 1, "failed": 0}
    assert (m / "disk1/Photos/keep/a.bin").read_bytes() == DATA
    assert changes.get_action(conn, aid)["state"] == "undone"


def test_restore_and_undo_buttons_on_the_pages(unraid, conn, dups, monkeypatch):
    from deedoop.worker import Worker
    from tests.test_web import make_client

    monkeypatch.setattr(Worker, "_run_next", lambda self: False)  # the "running" scan holds the queue

    m = dups
    allow(conn)
    gid = conn.execute("SELECT id FROM groups WHERE method = 'exact'").fetchone()[0]
    changes.mark_group_all(conn, gid, loose(conn, gid))
    aid = changes.create_removal(conn, m, "quarantine")
    run(unraid, aid)
    conn.execute("UPDATE jobs SET state = 'done' WHERE type = 'action'")  # run here, not by the worker
    seq = conn.execute("SELECT seq FROM action_items WHERE action_id = ? ORDER BY seq LIMIT 1", (aid,)).fetchone()[0]
    # a scan holds the queue, so the Undo waits and the pages say so
    with make_client(unraid) as client:
        sid = db.enqueue_job(conn, "scan", {})
        conn.execute("UPDATE jobs SET state = 'running' WHERE id = ?", (sid,))
        r = client.get("/changes")
        assert f'action="/changes/{aid}/undo"' in r.text and "Pick files" in r.text
        assert f'<a href="/log?job={sid}">Scan #{sid}</a> is running' in r.text
        r = client.get(f"/changes/{aid}")
        assert f'action="/changes/{aid}/restore"' in r.text and f'name="seq" value="{seq}"' in r.text
        r = client.post(f"/changes/{aid}/restore", data={})
        assert "Tick the files" in r.text
        r = client.post(f"/changes/{aid}/restore", data={"seq": [str(seq)]})
        assert f"Restore of 1 file queued: it starts when Scan #{sid} finishes" in r.text
        assert f'this starts when <a href="/log?job={sid}">Scan #{sid}</a> finishes' in r.text
        assert 'name="seq"' not in r.text  # no second restore while one waits


def _copy_move_action(unraid, conn):
    m = unraid.mnt
    for d in ("disk2/Backups", "user/Backups"):
        (m / d).mkdir(parents=True, exist_ok=True)
    src = write(m / "disks/usb/Backup/e.jpg", b"e" * 3000)
    db.set_settings(conn, {"shares": ["Photos", "Backups"]})
    add_custom_root(conn, m, str(m / "disks/usb/Backup"))
    scan(unraid)
    rid = conn.execute("SELECT id FROM roots WHERE share IS NULL").fetchone()[0]
    rows = queries.selection(conn, queries.BrowseFilter(loc=f"root:{rid}"))
    rule = plans.Rule("Photos/{year}/{name}", fallback="mtime")
    pid = plans.save(conn, f"root:{rid}", rule, {"loc": f"root:{rid}"}, plans.preview(conn, m, rows, rule))
    allow(conn)
    aid = changes.create_move(conn, m, pid)
    it = changes.action_items(conn, aid)[0][0]
    assert it["quarantine"] and it["note"] == "copy"
    return m, aid, src, Path(it["dst_path"]), Path(it["quarantine"])


def test_copy_move_undo_retry_after_failed_undo(unraid, conn):
    m, aid, src, dst, q = _copy_move_action(unraid, conn)
    assert run(unraid, aid)["done"] == 1
    assert dst.read_bytes() == b"e" * 3000 and q.read_bytes() == b"e" * 3000 and not src.exists()

    # Block src so Undo fails and overwrites note with "undo failed: ..."
    write(src, b"occupied")
    res = run(unraid, aid, changes.run_undo)
    assert res == {"undone": 0, "failed": 1}
    it = changes.action_items(conn, aid)[0][0]
    assert it["note"].startswith(changes.UNDO_FAILED)
    assert q.exists() and dst.exists()

    # Clear src and retry Undo: must still restore from quarantine, not rename dst
    src.unlink()
    res = run(unraid, aid, changes.run_undo)
    assert res == {"undone": 1, "failed": 0}
    assert src.read_bytes() == b"e" * 3000 and not dst.exists() and not q.exists()
    assert changes.get_action(conn, aid)["state"] == "undone"


def test_copy_move_reconcile_missing_and_mismatched_dst(unraid, conn):
    m, aid, src, dst, q = _copy_move_action(unraid, conn)
    _interrupted(conn, aid)

    # 1) dst does not exist yet: reset to pending with note="copy", retry still copy-moves
    assert run(unraid, aid)["done"] == 1
    it = changes.action_items(conn, aid)[0][0]
    assert it["status"] == "done" and it["quarantine"] and q.exists() and dst.exists()
    assert run(unraid, aid, changes.run_undo)["undone"] == 1

    # 2) unrelated file exists at dst (even with matching size & mtime_ns): must NOT quarantine src
    aid2 = changes.create_move(conn, m, conn.execute("SELECT plan_id FROM actions WHERE id = ?", (aid,)).fetchone()[0])
    it2 = _interrupted(conn, aid2)
    dst2 = Path(it2["dst_path"])
    st = src.stat()
    write(dst2, b"x" * st.st_size)
    os.utime(dst2, ns=(st.st_atime_ns, st.st_mtime_ns))
    a2 = conn.execute("SELECT * FROM actions WHERE id = ?", (aid2,)).fetchone()
    changes.reconcile(conn, a2, m)
    row = changes.action_items(conn, aid2)[0][0]
    assert row["status"] == "failed" and "does not match" in row["note"]
    assert src.read_bytes() == b"e" * 3000
    assert not Path(it2["quarantine"]).exists()


def test_run_purge_safety_and_lifecycle(unraid, conn, dups, photos, monkeypatch):  # noqa: F811
    from deedoop import similar
    from deedoop.control import Stopped
    from deedoop.engine import similar_threshold

    m = dups
    allow(conn)
    # 1) Skipped item (unwritable or unsafe path) keeps purged_at NULL while valid items still purge
    other = os.urandom(300_000)
    write(m / "disk1/Photos/keep/b.bin", other)
    write(m / "disk2/Photos/old/b copy.bin", other)
    scan(unraid)
    for gid in [r[0] for r in conn.execute("SELECT id FROM groups WHERE method = 'exact'")]:
        keep = conn.execute("SELECT MIN(gm.file_id) FROM group_members gm WHERE gm.group_id = ?", (gid,)).fetchone()[0]
        changes.mark_group(conn, gid, keep)
    aid = changes.create_removal(conn, m, "quarantine")
    run(unraid, aid)
    items = changes.action_items(conn, aid)[0]
    assert len(items) == 2
    # Corrupt one item's dst_path to point outside mnt (still matching quarantine dir pattern)
    bad_q = f"/outside/{changes.QUARANTINE_DIR}/{aid}/bad.bin"
    conn.execute("UPDATE action_items SET dst_path = ? WHERE action_id = ? AND seq = ?", (bad_q, aid, items[0]["seq"]))
    res = run(unraid, aid, changes.run_purge)
    assert res == {"purged": 1}
    assert changes.get_action(conn, aid)["purged_at"] is None
    assert not Path(items[1]["dst_path"]).exists()

    # 2) Stopped mid-purge still runs dir cleanup, purged_at check, and _finish
    write(m / "disk2/Photos/old/c copy.bin", DATA)
    write(m / "disk2/Photos/old/d copy.bin", DATA)
    scan(unraid)
    gid2 = conn.execute("SELECT id FROM groups WHERE method = 'exact'").fetchone()[0]
    changes.mark_group(conn, gid2, fid(conn, "a.bin"))
    aid2 = changes.create_removal(conn, m, "quarantine")
    run(unraid, aid2)
    it2 = changes.action_items(conn, aid2)[0]
    assert len(it2) == 2
    ctl = Control()
    calls = [0]
    real_cp = ctl.checkpoint

    def stop_on_second():
        calls[0] += 1
        if calls[0] == 2:
            raise Stopped("stopped by test")
        real_cp()

    monkeypatch.setattr(ctl, "checkpoint", stop_on_second)
    with pytest.raises(Stopped):
        changes.run_purge(changes.RunContext(unraid.db_path, m, aid2, ctl, Status()))
    a2 = changes.get_action(conn, aid2)
    assert a2["purged_at"] is None
    assert a2["counts"] == {"purged": 1, "done": 1}
    assert not Path(it2[0]["dst_path"]).exists() and Path(it2[1]["dst_path"]).exists()

    # 3) enqueue_due_purges includes 'failed' actions with quarantined items
    conn.execute("UPDATE actions SET state = 'failed', finished_at = 1 WHERE id = ?", (aid2,))
    conn.execute("UPDATE jobs SET state = 'done'")
    assert changes.enqueue_due_purges(conn, 30) == 1

    # 4) Similar removal purge verifies kept copy still exists and matches
    t = similar_threshold(db.get_settings(conn))
    pair = similar.queue(conn, t)[0]
    similar.decide(conn, pair["a"], pair["b"], "keep_b")
    changes.mark_reviewed(conn, t)
    aid3 = changes.create_removal(conn, m, "quarantine")
    run(unraid, aid3)
    sim_it = changes.action_items(conn, aid3)[0][0]
    Path(sim_it["keep_path"]).unlink()
    assert run(unraid, aid3, changes.run_purge) == {"purged": 0, "kept": 1}
    assert Path(sim_it["dst_path"]).exists()
    assert changes.get_action(conn, aid3)["purged_at"] is None


def test_run_purge_checks_copy_move_dst(unraid, conn):
    m, aid, _src, dst, q = _copy_move_action(unraid, conn)
    allow(conn, paranoid_checks=True)
    run(unraid, aid)
    # Missing dst keeps original in quarantine
    bak = dst.read_bytes()
    st = dst.stat()
    dst.unlink()
    assert run(unraid, aid, changes.run_purge) == {"purged": 0, "kept": 1}
    assert q.exists() and changes.get_action(conn, aid)["purged_at"] is None
    # Forged dst (same size/mtime, different bytes) keeps original in paranoid mode
    write(dst, b"f" * st.st_size)
    os.utime(dst, ns=(st.st_atime_ns, st.st_mtime_ns))
    assert run(unraid, aid, changes.run_purge) == {"purged": 0, "kept": 1}
    assert q.exists()
    # Real dst allows purge
    write(dst, bak)
    os.utime(dst, ns=(st.st_atime_ns, st.st_mtime_ns))
    assert run(unraid, aid, changes.run_purge) == {"purged": 1}
    assert not q.exists() and changes.get_action(conn, aid)["purged_at"] is not None


def test_purge_keeps_purged_at_null_while_item_is_running(unraid, conn):
    m = unraid.mnt
    aid = changes._new_action(conn, "remove", "quarantine", "Interrupted purge check")
    conn.execute("UPDATE actions SET state = 'failed', finished_at = 1 WHERE id = ?", (aid,))
    conn.execute(
        "INSERT INTO action_items(action_id, seq, file_id, keep_id, method, src_path, src_user, dst_path, "
        "size, mtime_ns, status) VALUES (?, 0, 1, 2, 'exact', ?, ?, ?, 10, 1, 'running')",
        (aid, str(m / "disk1/Photos/a.bin"), str(m / "user/Photos/a.bin"),
         str(m / f"disk1/Photos/.deedoop-quarantine/{aid}/a.bin")),
    )
    changes.close_action(conn, aid, "purge")
    assert changes.get_action(conn, aid)["purged_at"] is None


def test_hardlink_undo_moved_keep_missing_src_and_rollback_error(unraid, conn, dups, monkeypatch):
    m = dups
    allow(conn)
    write(m / "disk1/Photos/again/a.bin", DATA)
    write(m / "disk1/Photos/third/a.bin", DATA)
    scan(unraid)
    gid = conn.execute("SELECT id FROM groups WHERE method = 'exact'").fetchone()[0]
    keep_id = fid(conn, "a.bin", "keep")
    changes.mark_group(conn, gid, keep_id)
    aid = changes.create_removal(conn, m, "hardlink", [fid(conn, "a.bin", "again"), fid(conn, "a.bin", "third")])
    assert run(unraid, aid)["done"] == 2

    # Move keep_path via Organize (_index_moved) before Undo: Undo finds keep_id at new path
    old_keep = m / "disk1/Photos/keep/a.bin"
    new_keep = m / "disk1/Photos/sorted/a.bin"
    new_keep.parent.mkdir(parents=True)
    os.rename(old_keep, new_keep)
    changes._index_moved(conn, keep_id, str(new_keep))

    # Remove one hardlinked src completely before Undo: restore still succeeds
    third = m / "disk1/Photos/third/a.bin"
    third.unlink()
    assert run(unraid, aid, changes.run_undo) == {"undone": 2, "failed": 0}
    assert (m / "disk1/Photos/again/a.bin").read_bytes() == DATA
    assert third.read_bytes() == DATA

    # When src still exists and keep_path is gone everywhere, Undo reports Skip cleanly (not Exists)
    os.rename(new_keep, old_keep)
    changes._index_moved(conn, keep_id, str(old_keep))
    scan(unraid)
    gid = conn.execute("SELECT id FROM groups WHERE method = 'exact'").fetchone()[0]
    changes.mark_group(conn, gid, fid(conn, "a.bin", "keep"))
    aid2 = changes.create_removal(conn, m, "hardlink", [fid(conn, "a.bin", "again")])
    assert run(unraid, aid2)["done"] == 1
    old_keep.unlink()
    assert run(unraid, aid2, changes.run_undo) == {"undone": 0, "failed": 1}
    assert "kept copy is gone" in changes.action_items(conn, aid2)[0][0]["note"]

    # If hardlink creation AND rollback both fail, item is marked 'failed' with quarantine path
    write(old_keep, DATA)
    scan(unraid)
    gid = conn.execute("SELECT id FROM groups WHERE method = 'exact'").fetchone()[0]
    changes.mark_group(conn, gid, fid(conn, "a.bin", "keep"))
    aid3 = changes.create_removal(conn, m, "hardlink", [fid(conn, "a.bin", "third")])
    real_fs = changes._fs

    def fail_link_and_rollback(fn, *args, **kw):
        if fn is changes.safepath.link:
            raise OSError(1, "link failed")
        if fn is changes.safepath.rename_noclobber and changes.QUARANTINE_DIR in str(args[0]):
            raise OSError(5, "rollback failed")
        return real_fs(fn, *args, **kw)

    monkeypatch.setattr(changes, "_fs", fail_link_and_rollback)
    run(unraid, aid3)
    it3 = changes.action_items(conn, aid3)[0][0]
    assert it3["status"] == "failed" and it3["dst_path"] in it3["note"]


def test_worker_undo_crash_updates_action_counts_without_breaking_normal_failures(unraid, conn, dups, monkeypatch):
    from deedoop import worker as worker_mod

    allow(conn)
    write(dups / "disk1/Photos/again/a.bin", DATA)
    scan(unraid)
    gid = conn.execute("SELECT id FROM groups WHERE method = 'exact'").fetchone()[0]
    changes.mark_group(conn, gid, fid(conn, "a.bin", "keep"))
    aid = changes.create_removal(conn, dups, "quarantine")
    assert run(unraid, aid)["done"] == 2
    conn.execute("UPDATE jobs SET state = 'done' WHERE type = 'scan'")
    conn.execute("UPDATE jobs SET state = 'done' WHERE type = 'action'")

    changes.request_undo(conn, dups, aid)
    real_undo = changes.run_undo

    def dies_mid_undo(ctx):
        # Undo first item, then die on second before finally runs
        c = db.connect(ctx.db_path)
        it = changes.action_items(c, aid)[0][0]
        c.execute("UPDATE action_items SET status = 'undone', note = 'restored' WHERE action_id = ? AND seq = ?",
                  (aid, it["seq"]))
        c.close()
        raise MemoryError()

    monkeypatch.setattr(worker_mod.changes, "run_undo", dies_mid_undo)
    assert worker_mod.Worker(unraid)._run_next()
    monkeypatch.undo()
    a = changes.get_action(conn, aid)
    assert a["state"] == "done" and a["can_undo"] and a["counts"] == {"undone": 1, "done": 1}

    # Normal Undo failure (e.g. one item blocked) still leaves state='done' and can_undo=True
    it2 = [i for i in changes.action_items(conn, aid)[0] if i["status"] == "done"][0]
    write(Path(it2["src_path"]), b"blocked")
    assert real_undo(changes.RunContext(unraid.db_path, dups, aid, Control(), Status())) == {"undone": 0, "failed": 1}
    a = changes.get_action(conn, aid)
    assert a["state"] == "done" and a["can_undo"] and a["undo_failed"] == 1


def test_list_actions_runs_in_constant_queries_and_matches_get_action(unraid, conn):
    """L2: /changes must hydrate N actions in O(1) SQL queries, matching get_action()."""
    import json

    aids = []
    for i in range(15):
        kind, mode = ("move", "move") if i % 3 == 0 else ("remove", "delete" if i % 5 == 0 else "quarantine")
        state = ("done", "stopped", "failed", "undone")[i % 4]
        aid = conn.execute(
            "INSERT INTO actions(kind, mode, label, state, counts, created_at, finished_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (kind, mode, f"action {i}", state, json.dumps({"done": i}), 100.0 + i, 200.0 + i),
        ).lastrowid
        aids.append(aid)
        if i == 0:
            continue  # exercise an action with zero items
        for seq in range(3):
            status = ("done", "purged", "running")[seq % 3] if i % 2 else "done"
            note = (changes.UNDO_FAILED + "x") if seq == 1 and i % 4 == 1 else (
                changes.KEPT_BACK + "y" if seq == 2 and i % 4 == 2 else ""
            )
            quarantine = f"/mnt/q/{aid}/{seq}" if kind == "move" and seq == 0 else ""
            dst_path = f"/mnt/dst/{aid}/{seq}" if (kind == "remove" and mode == "quarantine") or kind == "move" else ""
            conn.execute(
                "INSERT INTO action_items(action_id, seq, file_id, src_path, src_user, dst_path, quarantine, size, mtime_ns, status, note) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)",
                (aid, seq, aid * 10 + seq, f"/mnt/src/{aid}/{seq}", f"/user/src/{aid}/{seq}", dst_path, quarantine, 1000 + seq, status, note),
            )
    conn.execute(
        "INSERT INTO jobs(type, params, state, created_at) VALUES ('undo', ?, 'queued', 300.0)",
        (json.dumps({"action_id": aids[3]}),),
    )
    conn.commit()

    calls: list[str] = []
    conn.set_trace_callback(calls.append)
    try:
        listed = changes.list_actions(conn, limit=100)
    finally:
        conn.set_trace_callback(None)

    assert len(listed) == 15
    assert len(calls) <= 6, f"expected O(1) queries, got {len(calls)}: {calls}"
    expected = [changes.get_action(conn, a["id"]) for a in listed]
    assert listed == expected
