"""After a change, groups are brought up to date from the files it touched,
read through their own rows (found live: a Change job sat in "Building
duplicate groups" for hours after its files were done, on ~2M files).

Without ANALYZE, SQLite gave a long IN list of file ids to the inner loop:
it walked every hash (or every group) of the index and probed the list for
each row, about a billion lookups for 500 files."""

import re

from deedoop import changes, similar

LONG_LIST = 500  # the chunk size the lookups use

# A step that walks a whole index (every hash of a kind, every group of a
# method) instead of looking up the touched files.
WALKS = re.compile(r"^SCAN |\((kind|method)=\?\)$")


def _setup(conn) -> list[int]:
    conn.execute("INSERT INTO roots(id, path, disk, share, user_path, created_at) "
                 "VALUES (1, '/mnt/disk1/P', 'disk1', 'P', '/mnt/user/P', 0)")
    ids = []
    for i in range(LONG_LIST + 20):
        fid = conn.execute("INSERT INTO files(root_id, dir, name, size, mtime_ns, dev, inode, nlink, ext, "
                           "last_seen_run) VALUES (1, 'd', ?, 10, 0, 1, ?, 1, 'jpg', 1)", (f"n{i}", i + 1)).lastrowid
        for kind in ("blake3", "img_exact"):
            conn.execute("INSERT INTO hashes(file_id, kind, value) VALUES (?, ?, ?)",
                         (fid, kind, f"{kind}{i % 7}".encode()))
        ids.append(fid)
    zid = conn.execute("INSERT INTO files(root_id, dir, name, size, mtime_ns, dev, inode, nlink, ext, last_seen_run) "
                       "VALUES (1, '', 't.zip', 99, 0, 1, 9999, 1, 'zip', 1)").lastrowid
    conn.execute("INSERT INTO archives(file_id, kind, indexed_at) VALUES (?, 'zip', 0)", (zid,))
    for i in range(3):
        mid = conn.execute("INSERT INTO files(root_id, dir, name, container_id, size, mtime_ns, dev, inode, nlink, "
                           "ext, last_seen_run) VALUES (1, 'Takeout', ?, ?, 10, 0, 1, 0, 1, 'jpg', 1)",
                           (f"m{i}", zid)).lastrowid
        conn.execute("INSERT INTO hashes(file_id, kind, value) VALUES (?, 'blake3', ?)", (mid, f"blake3{i}".encode()))
    for a, b in zip(ids[:40], ids[1:41], strict=True):
        conn.execute("INSERT INTO similar_pairs(a, b, pdist, ddist) VALUES (?, ?, 2, 2)", (a, b))
    conn.commit()
    return ids


def _long_lookups(conn, run) -> list[str]:
    sqls: list[str] = []
    conn.set_trace_callback(sqls.append)
    try:
        run()
    finally:
        conn.set_trace_callback(None)
    # the lookups that join tables over a long list of ids
    return [s for s in sqls if s.count(",") >= LONG_LIST - 1 and " JOIN " in s and s.lstrip().upper().startswith(
        ("SELECT", "WITH"))]


def _walks(conn, sql: str) -> list[str]:
    return [r[3] for r in conn.execute("EXPLAIN QUERY PLAN " + sql) if WALKS.search(r[3])]


def test_change_regroup_looks_up_the_touched_files(conn):
    ids = _setup(conn)
    lookups = _long_lookups(conn, lambda: changes._refresh_groups(conn, set(ids[:LONG_LIST])))
    assert any("hashes hm" in s for s in lookups), "the archives sharing the files' content are looked up"
    for sql in lookups:
        assert not _walks(conn, sql), (sql[:200], _walks(conn, sql))


def test_review_decision_regroup_looks_up_the_photos(conn):
    """A decision in a big similar group rebuilds that group: its photos are
    looked up, not every similar group of the index."""
    ids = _setup(conn)
    conn.executemany("INSERT OR IGNORE INTO similar_pairs(a, b, pdist, ddist) VALUES (?, ?, 2, 2)",
                     list(zip(ids[:-1], ids[1:], strict=True)))
    similar.rebuild_similar_groups(conn, 8)
    lookups = _long_lookups(conn, lambda: similar.rebuild_similar_around(conn, 8, ids[0], ids[1]))
    assert len(lookups) >= 2
    for sql in lookups:
        assert not _walks(conn, sql), (sql[:200], _walks(conn, sql))
