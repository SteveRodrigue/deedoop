"""Files that are no longer on disk are dropped from the index with everything
known about them, and nothing is dropped for a disk that is missing (prune.py)."""

import os
import time

from deedoop import db, prune
from deedoop.control import Control, Status, Stopped
from deedoop.discovery import add_custom_root
from deedoop.engine import ScanContext, run_scan
from deedoop.scanner import Excluder, walk_root
from tests.conftest import write


def select(conn, *shares):
    db.set_settings(conn, {"shares": list(shares)})


def scan_log(cfg) -> tuple[dict, list[str]]:
    c = db.connect(cfg.db_path)
    try:
        jid = db.enqueue_job(c, "scan")
    finally:
        c.close()
    st = Status()
    st.reset(job=jid, type="scan")
    out = run_scan(ScanContext(cfg.db_path, cfg.mnt, jid, Control(), st))
    return out, [m for _, _, m in st.drain_log()]


def fid(conn, name):
    r = conn.execute("SELECT id FROM files WHERE name = ?", (name,)).fetchone()
    return r[0] if r else None


def count(conn, sql, *args):
    return conn.execute(sql, args).fetchone()[0]


def test_a_deleted_file_is_dropped_with_everything_known_about_it(unraid, conn):
    m = unraid.mnt
    data = os.urandom(100_000)
    write(m / "disk1/Photos/a.jpg", data)
    b = write(m / "disk2/Photos/b.jpg", data)
    write(m / "disk2/Photos/keep.txt", b"still here")
    select(conn, "Photos")
    scan_log(unraid)
    a_id, b_id = fid(conn, "a.jpg"), fid(conn, "b.jpg")
    # what other scanners and Review would have stored about b
    conn.execute("INSERT OR REPLACE INTO media(file_id, extracted_at) VALUES (?, 0)", (b_id,))  # ExifTool may have made one
    conn.execute("INSERT OR REPLACE INTO av(file_id, kind, probed_at) VALUES (?, 'audio', 0)", (b_id,))
    conn.execute("INSERT OR REPLACE INTO fingerprints(file_id, kind, value) VALUES (?, 'afp', x'00')", (b_id,))
    conn.execute("INSERT INTO similar_pairs(a, b, pdist, ddist) VALUES (?, ?, 1, 1)", (a_id, b_id))
    conn.execute("INSERT INTO media_pairs(a, b, kind, score) VALUES (?, ?, 'audio', 0.9)", (a_id, b_id))
    conn.execute("INSERT INTO marks(file_id, keep_id, method, marked_at) VALUES (?, ?, 'exact', 0)", (b_id, a_id))
    assert count(conn, "SELECT COUNT(*) FROM hashes WHERE file_id = ?", b_id) >= 1
    b.unlink()
    out, lines = scan_log(unraid)
    assert out["groups"] == 0
    assert fid(conn, "b.jpg") is None
    for table, col in (("hashes", "file_id"), ("media", "file_id"), ("av", "file_id"), ("fingerprints", "file_id"),
                       ("similar_pairs", "b"), ("media_pairs", "b"), ("marks", "file_id"),
                       ("group_members", "file_id")):
        assert count(conn, f"SELECT COUNT(*) FROM {table} WHERE {col} = ?", b_id) == 0, table
    assert fid(conn, "a.jpg") == a_id and fid(conn, "keep.txt")
    assert "disk2: 1 files, 0 new, 0 changed, 1 no longer on disk (dropped from the index)" in lines


def test_files_marked_gone_by_an_older_version_are_dropped_too(unraid, conn):
    write(unraid.mnt / "disk1/Photos/a.jpg", b"a")
    select(conn, "Photos")
    scan_log(unraid)
    conn.execute("UPDATE files SET state = 'gone'")  # as deedoop up to 0.29 left them
    (unraid.mnt / "disk1/Photos/a.jpg").unlink()
    scan_log(unraid)
    assert count(conn, "SELECT COUNT(*) FROM files") == 0


def test_an_unmounted_disk_keeps_its_files(unraid, conn):
    m = unraid.mnt
    write(m / "disk2/Photos/b.jpg", b"on disk2")
    write(m / "disk1/Photos/a.jpg", b"on disk1")
    select(conn, "Photos")
    scan_log(unraid)
    # disk2 is not mounted: its mount folder is empty (or missing)
    for p in sorted((m / "disk2").rglob("*"), reverse=True):
        p.unlink() if p.is_file() else p.rmdir()
    scan_log(unraid)
    assert fid(conn, "b.jpg") is not None
    (m / "disk2").rmdir()
    scan_log(unraid)
    assert fid(conn, "b.jpg") is not None


def test_a_share_folder_deleted_from_a_mounted_disk_is_dropped(unraid, conn):
    m = unraid.mnt
    write(m / "disk2/Photos/sub/b.jpg", b"on disk2")
    write(m / "disk1/Photos/a.jpg", b"on disk1")
    select(conn, "Photos")
    scan_log(unraid)
    for p in sorted((m / "disk2/Photos").rglob("*"), reverse=True):
        p.unlink() if p.is_file() else p.rmdir()
    (m / "disk2/Photos").rmdir()  # disk2 still holds Docs: it is mounted
    _, lines = scan_log(unraid)
    assert fid(conn, "b.jpg") is None
    assert count(conn, "SELECT COUNT(*) FROM roots WHERE path = ?", str(m / "disk2/Photos")) == 0
    assert fid(conn, "a.jpg") is not None
    assert any("disk2/Photos is no longer on disk2: 1 files dropped" in x for x in lines)


def test_a_share_emptied_on_one_disk_drops_its_files(unraid, conn):
    write(unraid.mnt / "disk1/Photos/a.jpg", b"a")
    b = write(unraid.mnt / "disk2/Photos/b.jpg", b"b")
    select(conn, "Photos")
    scan_log(unraid)
    b.unlink()  # the folder stays, empty
    scan_log(unraid)
    assert fid(conn, "b.jpg") is None


def test_an_empty_custom_folder_keeps_its_files(unraid, conn):
    usb = unraid.mnt / "disks/usb"
    f = write(usb / "Backup/x.bin", b"on the usb disk")
    add_custom_root(conn, unraid.mnt, str(usb))
    scan_log(unraid)
    f.unlink()
    (usb / "Backup").rmdir()  # unmounted: the mount folder is left empty
    _, lines = scan_log(unraid)
    assert fid(conn, "x.bin") is not None
    assert any("the folder is empty" in x for x in lines)


def test_a_stopped_walk_drops_nothing(unraid, conn):
    write(unraid.mnt / "disk1/Photos/a.jpg", b"a")
    b = write(unraid.mnt / "disk1/Photos/deeper/b.jpg", b"b")
    select(conn, "Photos")
    scan_log(unraid)
    b.unlink()
    root = conn.execute("SELECT * FROM roots WHERE disk = 'disk1'").fetchone()
    ctl = Control()
    ctl.stop("stopped by user")
    st = Status()
    st.reset(job=99, type="scan")
    try:
        walk_root(conn, root, 99, Excluder([]), ctl, st)
    except Stopped:
        pass
    assert fid(conn, "b.jpg") is not None


def test_an_unreadable_folder_keeps_its_files(unraid, conn, monkeypatch):
    write(unraid.mnt / "disk1/Photos/a.jpg", b"a")
    write(unraid.mnt / "disk1/Photos/locked/b.jpg", b"b")
    select(conn, "Photos")
    scan_log(unraid)
    real = os.scandir

    def scandir(p):
        if str(p).endswith("locked"):
            raise PermissionError(13, "Permission denied")
        return real(p)

    monkeypatch.setattr(os, "scandir", scandir)
    scan_log(unraid)
    assert fid(conn, "b.jpg") is not None


def _quarantine_action(conn, file_id, purged=False):
    aid = conn.execute("INSERT INTO actions(kind, mode, label, state, created_at, finished_at, purged_at) "
                       "VALUES ('remove', 'quarantine', 'x', 'done', 0, 0, ?)",
                       (time.time() if purged else None,)).lastrowid
    conn.execute("INSERT INTO action_items(action_id, seq, file_id, src_path, src_user, size, mtime_ns, status) "
                 "VALUES (?, 1, ?, 'x', 'x', 1, 1, 'done')", (aid, file_id))
    return aid


def test_a_removal_that_can_still_be_undone_keeps_its_row(unraid, conn):
    b = write(unraid.mnt / "disk1/Photos/b.jpg", b"b")
    select(conn, "Photos")
    scan_log(unraid)
    b_id = fid(conn, "b.jpg")
    aid = _quarantine_action(conn, b_id)
    b.unlink()  # moved to the quarantine
    scan_log(unraid)
    assert conn.execute("SELECT state FROM files WHERE id = ?", (b_id,)).fetchone()[0] == "gone"
    conn.execute("UPDATE actions SET purged_at = ? WHERE id = ?", (time.time(), aid))  # quarantine emptied
    scan_log(unraid)
    assert fid(conn, "b.jpg") is None


def test_orphan_members_and_review_decisions_are_dropped(unraid, conn):
    write(unraid.mnt / "disk1/Photos/a.jpg", b"a")
    select(conn, "Photos")
    scan_log(unraid)
    a_id = fid(conn, "a.jpg")
    conn.execute("INSERT INTO files(root_id, dir, name, container_id, size, mtime_ns, dev, inode, nlink, ext, "
                 "last_seen_run) SELECT root_id, 'z', 'nested.jpg', 999999, 1, 0, 0, 0, 1, 'jpg', 1 FROM files "
                 "WHERE id = ?", (a_id,))
    b3 = conn.execute("SELECT value FROM hashes WHERE file_id = ? AND kind = 'blake3'", (a_id,)).fetchone()
    known = b3[0] if b3 else b"known"
    if not b3:
        conn.execute("INSERT INTO hashes(file_id, kind, value) VALUES (?, 'blake3', ?)", (a_id, known))
    conn.execute("INSERT INTO reviews(key_a, key_b, decision, decided_at) VALUES (?, ?, 'both', 0)", (known, known))
    conn.execute("INSERT INTO reviews(key_a, key_b, decision, decided_at) VALUES (?, x'01', 'both', 0)", (known,))
    conn.execute("INSERT INTO media_reviews(key_a, key_b, decision, decided_at) VALUES (x'02', x'03', 'both', 0)")
    out = prune.drop_orphans(conn)
    assert out == {"members": 1, "reviews": 1, "media_reviews": 1}
    assert count(conn, "SELECT COUNT(*) FROM reviews") == 1


def test_thumbnails_of_dropped_files_are_deleted(unraid, conn, tmp_path):
    write(unraid.mnt / "disk1/Photos/a.jpg", b"a")
    select(conn, "Photos")
    scan_log(unraid)
    a_id = fid(conn, "a.jpg")
    thumbs = tmp_path / "thumbs"
    keep = write(thumbs / "240" / f"{a_id % 256:02x}" / f"{a_id}-1-1.jpg", b"jpg")
    gone = write(thumbs / "poster" / "07" / "99999-1-1.jpg", b"jpg")
    assert prune.drop_orphan_thumbnails(conn, thumbs) == 1
    assert keep.exists() and not gone.exists()


def test_deleting_files_uses_the_members_index(unraid, conn):
    """The archive triggers looked for members with a plain "container_id = id",
    which reads the whole files table for every changed or deleted file."""
    sqls = {r[0]: r[1] for r in conn.execute("SELECT name, sql FROM sqlite_master WHERE type = 'trigger'")}
    for name in ("files_changed_archive", "files_state_members", "files_deleted_members"):
        assert "container_id != 0" in sqls[name], name
    plan = " ".join(r[3] for r in conn.execute(
        "EXPLAIN QUERY PLAN DELETE FROM files WHERE container_id = ? AND container_id != 0", (5,)))
    assert "files_container" in plan
    assert count(conn, "SELECT COUNT(*) FROM sqlite_master WHERE name = 'sidecars_json'") == 1


def test_upgrade_moves_fingerprints_out_of_hashes(unraid):
    c = db.connect(unraid.db_path)
    version = next(i for i, m in enumerate(db.MIGRATIONS) if getattr(m, "name", "") == "fingerprints")
    c.execute("ALTER TABLE archives DROP COLUMN unstored")  # later upgrades
    c.execute("ALTER TABLE archives DROP COLUMN resume_at")
    c.execute("DROP INDEX marks_size")  # later upgrade
    c.execute("ALTER TABLE marks DROP COLUMN size")
    c.execute("DROP TRIGGER files_changed_fingerprint")
    c.execute("DROP TABLE fingerprints")
    c.execute(f"PRAGMA user_version={version}")
    c.execute("INSERT INTO roots(id, path, disk, user_path, created_at) VALUES (1, '/mnt/disk1/M', 'disk1', 'x', 0)")
    c.execute("INSERT INTO files(id, root_id, dir, name, size, mtime_ns, dev, inode, nlink, ext, last_seen_run) "
              "VALUES (1, 1, '', 'song.mp3', 10, 0, 1, 1, 1, 'mp3', 1)")
    c.execute("INSERT INTO hashes(file_id, kind, value) VALUES (1, 'afp', x'0102030405060708'), (1, 'mkey', x'aa')")
    c.close()
    db.init(unraid.db_path)
    c = db.connect(unraid.db_path)
    assert [tuple(r) for r in c.execute("SELECT kind, value FROM fingerprints")] == [("afp", bytes.fromhex("0102030405060708"))]
    assert [r[0] for r in c.execute("SELECT kind FROM hashes")] == ["mkey"]
    # a changed file loses its fingerprint, like its hashes
    c.execute("UPDATE files SET size = 11 WHERE id = 1")
    assert c.execute("SELECT COUNT(*) FROM fingerprints").fetchone()[0] == 0
    c.close()


def test_orphan_members_go_in_small_transactions_level_by_level(unraid, conn, monkeypatch):
    """Issue #81: the members of a deleted archive are dropped in batches like
    gone files, never in one transaction over every member; members of an
    archive inside it go in the next round."""
    write(unraid.mnt / "disk1/Photos/a.jpg", b"a")
    select(conn, "Photos")
    scan_log(unraid)
    a_id = fid(conn, "a.jpg")
    add = ("INSERT INTO files(id, root_id, dir, name, container_id, size, mtime_ns, dev, inode, nlink, ext, "
           "last_seen_run) SELECT ?, root_id, 'z', ?, ?, 1, 0, 0, 0, 1, 'zip', 1 FROM files WHERE id = ?")
    for i in range(5):
        conn.execute(add, (900_000 + i, f"m{i}.zip", 999_999, a_id))  # their archive is gone
    conn.execute(add, (910_000, "inner.jpg", 900_000, a_id))  # inside m0.zip
    monkeypatch.setattr(prune, "BATCH", 2)
    monkeypatch.setattr(prune._delete_ids, "__defaults__", (2,))
    trace: list[str] = []
    conn.set_trace_callback(trace.append)
    out = prune.drop_orphans(conn)
    conn.set_trace_callback(None)
    assert out["members"] >= 5  # the inner one goes with m0.zip or in the next round
    assert sum(s.startswith("BEGIN IMMEDIATE") for s in trace) >= 3  # 2 + 2 + 1
    assert count(conn, "SELECT COUNT(*) FROM files WHERE container_id != 0") == 0


def test_drop_root_marks_scan_dirty_and_drop_orphans_does_not(unraid, conn):
    """drop_root() notes dropped files in scan_dirty (keys + flags) before
    deleting them, so groups, archive coverage, and totals refresh on scan;
    drop_orphans() leaves scan_dirty empty."""
    from deedoop import dirty, engine, totals
    from tests.conftest import scan
    from tests.test_archives import make_zip

    m = unraid.mnt
    write(m / "disk1/Photos/keep.bin", b"k" * 2000)
    write(m / "disk1/Photos/pack.zip", make_zip({"only.bin": b"u" * 500}))
    write(m / "disks/usb/Backup/dup.bin", b"d" * 2000)
    write(m / "disks/usb/Backup/only_usb.bin", b"u" * 500)
    write(m / "disks/usb/stay.txt", b"mounted")
    select(conn, "Photos")
    db.set_settings(conn, {"archives_everywhere": True})
    add_custom_root(conn, m, str(m / "disks/usb/Backup"))
    scan(unraid)

    keep_id = fid(conn, "keep.bin")
    dup_id = fid(conn, "dup.bin")
    only_usb_id = fid(conn, "only_usb.bin")
    mem_id = conn.execute("SELECT id FROM files WHERE name = 'only.bin' AND container_id != 0").fetchone()[0]
    h_dup, h_only = b"x" * 32, b"u" * 32
    with db.Tx(conn):
        conn.execute("UPDATE files SET inode = 20001 WHERE id = ?", (dup_id,))
        conn.execute("UPDATE files SET inode = 20002 WHERE id = ?", (only_usb_id,))
        conn.executemany("INSERT OR REPLACE INTO hashes(file_id, kind, value) VALUES (?, 'blake3', ?)",
                         [(keep_id, h_dup), (dup_id, h_dup), (only_usb_id, h_only), (mem_id, h_only)])
        dirty.clear(conn)
    engine.regroup(conn, db.get_settings(conn))
    totals.refresh(conn, "scan", None)
    assert count(conn, "SELECT COUNT(*) FROM groups WHERE method = 'exact' AND wasted > 0") == 1
    assert tuple(conn.execute("SELECT cov_exact, cov_new FROM archives").fetchone()) == (1, 0)
    assert totals.read(conn, "dashboard").value["stats"]["groups"] == 1

    # Vanish the custom root while disk1/Photos is completely unchanged.
    (m / "disks/usb/Backup/dup.bin").unlink()
    (m / "disks/usb/Backup/only_usb.bin").unlink()
    (m / "disks/usb/Backup").rmdir()
    out = scan(unraid)
    assert not out.get("unchanged")
    assert out["groups"] == 0
    assert count(conn, "SELECT COUNT(*) FROM groups WHERE method = 'exact' AND wasted > 0") == 0
    assert tuple(conn.execute("SELECT cov_exact, cov_new FROM archives").fetchone()) == (0, 1)
    assert totals.read(conn, "dashboard").value["stats"]["groups"] == 0
    assert count(conn, "SELECT COUNT(*) FROM scan_dirty") == 0

    # Direct drop_root() on a root with photo/media/archive rows populates scan_dirty;
    # drop_orphans() afterwards does not.
    r_id = conn.execute("INSERT INTO roots(path, disk, user_path, source, created_at) "
                        "VALUES ('/mnt/disks/usb2', 'usb2', '/mnt/disks/usb2', 'custom', 0)").lastrowid
    f_id = conn.execute("INSERT INTO files(root_id, dir, name, size, mtime_ns, dev, inode, nlink, ext, last_seen_run) "
                        "VALUES (?, '', 'p.jpg', 10, 0, 1, 30001, 1, 'jpg', 1)", (r_id,)).lastrowid
    conn.execute("INSERT INTO hashes(file_id, kind, value) VALUES (?, 'blake3', x'aa'), (?, 'phash', x'bb')", (f_id, f_id))
    root = conn.execute("SELECT * FROM roots WHERE id = ?", (r_id,)).fetchone()
    assert prune.drop_root(conn, root) == 1
    d = dirty.read(conn)
    assert {dirty.FILES, dirty.PHOTO_PAIRS} <= d.flags
    assert b"\xaa" in d.keys["blake3"]

    with db.Tx(conn):
        dirty.clear(conn)
    conn.execute("INSERT INTO files(root_id, dir, name, container_id, size, mtime_ns, dev, inode, nlink, ext, "
                 "last_seen_run) VALUES (?, '', 'orphan.jpg', 999999, 1, 0, 0, 0, 1, 'jpg', 1)", (r_id,))
    assert prune.drop_orphans(conn)["members"] == 1
    assert count(conn, "SELECT COUNT(*) FROM scan_dirty") == 0


def test_delete_ids_batches_archive_member_children(unraid, conn, monkeypatch):
    """M3: _delete_ids deletes child archive members (and nested children) in
    chunks of ``batch`` before deleting parent archive rows."""
    r_id = conn.execute("INSERT INTO roots(path, disk, user_path, source, created_at) "
                        "VALUES ('/mnt/disk1/Z', 'disk1', '/mnt/user/Z', 'custom', 0)").lastrowid
    ins = ("INSERT INTO files(root_id, dir, name, container_id, size, mtime_ns, dev, inode, nlink, ext, last_seen_run) "
           "VALUES (?, '', ?, ?, 100, 0, 1, ?, 1, ?, 1)")
    a1 = conn.execute(ins, (r_id, "a1.zip", 0, 1, "zip")).lastrowid
    a2 = conn.execute(ins, (r_id, "a2.zip", 0, 2, "zip")).lastrowid
    nested = conn.execute(ins, (r_id, "inner.zip", a1, 0, "zip")).lastrowid
    for i in range(4):
        conn.execute(ins, (r_id, f"m1_{i}.jpg", a1, 0, "jpg"))
        conn.execute(ins, (r_id, f"m2_{i}.jpg", a2, 0, "jpg"))
    for i in range(3):
        conn.execute(ins, (r_id, f"g_{i}.jpg", nested, 0, "jpg"))

    monkeypatch.setattr(prune._delete_ids, "__defaults__", (2,))
    trace: list[str] = []
    conn.set_trace_callback(trace.append)
    dropped = prune._delete_ids(conn, [a1, a2], batch=2, mark_dirty=False)
    conn.set_trace_callback(None)
    assert dropped == 2
    assert sum(s.startswith("BEGIN IMMEDIATE") for s in trace) >= 7
    assert count(conn, "SELECT COUNT(*) FROM files WHERE root_id = ?", r_id) == 0
