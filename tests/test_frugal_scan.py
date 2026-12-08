"""Frugal with the database (Steve, 2026-12-08): a scan writes only what
changed and rebuilds only what it touched (scanner.py, dirty.py, engine.py)."""

import os

from deedoop import db, dirty, totals
from deedoop.engine import _image_candidates
from deedoop.scanner import known_subfolders
from tests.conftest import scan, write


def select(conn, *shares):
    db.set_settings(conn, {"shares": list(shares)})


def _count_writes(conn):
    """A real table and trigger, so the scan's own connections are counted too."""
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS _writes (n INTEGER);
        CREATE TRIGGER IF NOT EXISTS _w_upd AFTER UPDATE ON files BEGIN INSERT INTO _writes VALUES (1); END;
        CREATE TRIGGER IF NOT EXISTS _w_ins AFTER INSERT ON files BEGIN INSERT INTO _writes VALUES (2); END;
        CREATE TRIGGER IF NOT EXISTS _g_ins AFTER INSERT ON groups BEGIN INSERT INTO _writes VALUES (3); END;
        CREATE TRIGGER IF NOT EXISTS _g_del AFTER DELETE ON groups BEGIN INSERT INTO _writes VALUES (4); END;
        DELETE FROM _writes;
    """)


def _writes(conn):
    return conn.execute("SELECT COUNT(*) FROM _writes").fetchone()[0]


def test_an_unchanged_rescan_writes_no_file_and_rebuilds_nothing(unraid, conn):
    m = unraid.mnt
    data = os.urandom(50_000)
    write(m / "disk1/Photos/a.bin", data)
    write(m / "disk2/Photos/b.bin", data)
    for i in range(20):
        write(m / f"disk1/Photos/many/{i}.txt", os.urandom(100 + i))
    select(conn, "Photos")
    first = scan(unraid)
    assert first["groups"] == 1
    saved = totals.read(conn, "dashboard")
    _count_writes(conn)
    again = scan(unraid)
    assert again["unchanged"] and again["groups"] == 1  # the last numbers, not a recount
    assert _writes(conn) == 0  # 0.43 rewrote every file's row and every group here
    assert totals.read(conn, "dashboard").at == saved.at  # totals stay as they were


def test_a_change_rebuilds_only_its_own_group(unraid, conn):
    m = unraid.mnt
    one, two = os.urandom(40_000), os.urandom(60_000)
    write(m / "disk1/Photos/one.bin", one)
    write(m / "disk2/Photos/one copy.bin", one)
    write(m / "disk1/Photos/two.bin", two)
    write(m / "disk2/Photos/two copy.bin", two)
    select(conn, "Photos")
    assert scan(unraid)["groups"] == 2
    ids = {r["size"]: r["id"] for r in conn.execute("SELECT id, size FROM groups WHERE method = 'exact'")}
    write(m / "disk1/Photos/one third.bin", one)  # a third copy of one
    s = scan(unraid)
    assert s["groups"] == 2 and s.get("partial")
    after = {r["size"]: (r["id"], r["file_count"]) for r in conn.execute(
        "SELECT id, size, file_count FROM groups WHERE method = 'exact'")}
    assert after[60_000][0] == ids[60_000]  # untouched: same row, not rewritten
    assert after[40_000][1] == 3
    assert conn.execute("SELECT COUNT(*) FROM scan_dirty").fetchone()[0] == 0  # emptied once rebuilt


def test_a_deleted_file_and_folder_are_dropped_and_their_group_follows(unraid, conn):
    m = unraid.mnt
    data = os.urandom(30_000)
    write(m / "disk1/Photos/keep.bin", data)
    write(m / "disk1/Photos/old/deeper/copy.bin", data)
    write(m / "disk1/Photos/old-2/other.bin", os.urandom(10))  # a neighbour whose name starts the same
    write(m / "disk1/Photos/gone.txt", b"x")
    select(conn, "Photos")
    assert scan(unraid)["groups"] == 1
    import shutil

    shutil.rmtree(m / "disk1/Photos/old")
    (m / "disk1/Photos/gone.txt").unlink()
    assert scan(unraid)["groups"] == 0
    names = {r[0] for r in conn.execute("SELECT name FROM files WHERE container_id = 0")}
    assert names == {"keep.bin", "other.bin"}


def test_known_subfolders_skips_what_is_below_and_keeps_neighbours(conn):
    conn.execute("INSERT INTO roots(id, path, disk, user_path, created_at) VALUES (1, '/r', 'disk1', '/u', 0)")
    for i, d in enumerate(["", "a", "a/x", "a/x/y", "a-2", "a-2/z", "b/c", "bb"]):
        conn.execute("INSERT INTO files(root_id, dir, name, size, mtime_ns, dev, inode, nlink, ext, last_seen_run) "
                     "VALUES (1, ?, ?, 1, 0, 1, ?, 1, '', 1)", (d, f"f{i}", i + 1))
    assert list(known_subfolders(conn, 1, "")) == ["a", "a-2", "b", "bb"]
    assert list(known_subfolders(conn, 1, "a")) == ["x"]
    assert list(known_subfolders(conn, 1, "a/x")) == ["y"]
    assert list(known_subfolders(conn, 1, "b")) == ["c"]
    assert list(known_subfolders(conn, 1, "bb")) == []


def test_a_narrowed_phase_reads_only_touched_files_through_an_index(unraid, conn):
    m = unraid.mnt
    write(m / "disk1/Photos/a.jpg", b"not really a photo")
    select(conn, "Photos")
    scan(unraid)
    last = conn.execute("SELECT MAX(id) FROM jobs").fetchone()[0]
    dirty.set_since(conn, last)
    assert _image_candidates(conn, 1) == []  # nothing touched since the last scan
    sql = f"SELECT id FROM files f WHERE 1{dirty.narrow(conn)}"
    plan = " | ".join(r[3] for r in conn.execute(f"EXPLAIN QUERY PLAN {sql}"))
    assert "files_seen" in plan and "files_error" in plan, plan
    dirty.set_since(conn, None)
    assert dirty.narrow(conn) == ""


def test_the_notes_never_grow_past_their_limit(conn, monkeypatch):
    monkeypatch.setattr(dirty, "PARTIAL_LIMIT", 10)
    with db.Tx(conn):
        dirty.note_values(conn, [("blake3", bytes([i]) * 32) for i in range(30)])
    d = dirty.read(conn)
    assert d.full and not any(d.keys.values())
    assert conn.execute("SELECT COUNT(*) FROM scan_dirty").fetchone()[0] <= 2


def test_write_pairs_writes_only_the_difference(conn):
    from deedoop import db as dbm

    r = conn.execute("INSERT INTO roots(path, disk, share, user_path, created_at) "
                     "VALUES ('/mnt/disk1/P', 'disk1', 'P', '/mnt/user/P', 0)").lastrowid
    ids = [conn.execute("INSERT INTO files(root_id, dir, name, size, mtime_ns, dev, inode, nlink, ext, last_seen_run) "
                        "VALUES (?, '', ?, 10, 0, 1, ?, 1, 'jpg', 1)", (r, f"{i}.jpg", i)).lastrowid for i in range(5)]
    a, b, c, d, e = ids
    cols = ("a", "b", "pdist", "ddist")
    assert dbm.write_pairs(conn, "similar_pairs", [(a, b, 1, 1), (b, c, 2, 2), (c, d, 3, 3)], cols) == (3, 0)
    writes = []
    conn.set_trace_callback(lambda sql: writes.append(sql) if sql.lstrip().upper().startswith(
        ("INSERT", "UPDATE", "DELETE")) else None)
    # one kept, one changed, one gone, one new, one duplicate row
    added, removed = dbm.write_pairs(conn, "similar_pairs",
                                     [(a, b, 1, 1), (b, c, 5, 2), (d, e, 4, 4), (d, e, 9, 9)], cols)
    conn.set_trace_callback(None)
    assert (added, removed) == (1, 1)
    rows = conn.execute("SELECT a, b, pdist, ddist FROM similar_pairs ORDER BY a, b").fetchall()
    assert [tuple(x) for x in rows] == [(a, b, 1, 1), (b, c, 5, 2), (d, e, 4, 4)]
    writes.clear()
    conn.set_trace_callback(lambda sql: writes.append(sql) if sql.lstrip().upper().startswith(
        ("INSERT", "UPDATE", "DELETE")) else None)
    assert dbm.write_pairs(conn, "similar_pairs", [(a, b, 1, 1), (b, c, 5, 2), (d, e, 4, 4)], cols) == (0, 0)
    conn.set_trace_callback(None)
    assert writes == []  # nothing changed: nothing written
