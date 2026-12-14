"""Rebuilding the exact-copy and photo groups (engine.rebuild_*_groups).

Steve, 2026-12-13: at the end of a scan, "Building duplicate groups › exact
copies" ran one query for 46 minutes on his 2M-file index on an array disk
(the container log's stack: rebuild_exact_groups). The plan walked the hash
index in hash order and fetched each file by id in the same loop, one disk
seek per file, twice. The files are now read once, in id order."""

import random

import pytest

from deedoop import db, engine
from tests.test_candidate_search import _index


def _old(conn, kind: str, only: bool, members: bool = True) -> list[dict]:
    """The rebuild's query as it was, as the reference for what it must find."""
    if kind == "blake3":
        src = ("_only o CROSS JOIN hashes h ON h.kind = 'blake3' AND h.value = o.v CROSS JOIN files f ON f.id = h.file_id"
               if only else "files f JOIN hashes h ON h.file_id = f.id AND h.kind = 'blake3'")
        sql = f"""
            WITH live AS (SELECT f.id, f.size, f.ext, f.container_id, {engine.PHYS} AS phys, h.value FROM {src}
                JOIN roots r ON r.id = f.root_id
                WHERE f.state = 'present' AND r.enabled = 1 AND f.size >= :min AND (:members OR f.container_id = 0)),
            keys AS (SELECT size, value FROM live GROUP BY size, value HAVING COUNT(DISTINCT phys) > 1)
            SELECT live.* FROM live JOIN keys USING (size, value) ORDER BY live.size, live.value, live.id"""
    else:
        src = ("_only o CROSS JOIN hashes i ON i.kind = 'img_exact' AND i.value = o.v CROSS JOIN files f ON f.id = i.file_id"
               if only else "files f JOIN hashes i ON i.file_id = f.id AND i.kind = 'img_exact'")
        sql = f"""
            WITH live AS (SELECT f.id, f.size, f.ext, f.container_id, {engine.PHYS} AS phys, i.value AS img,
                                 b.value AS full FROM {src}
                JOIN roots r ON r.id = f.root_id
                JOIN hashes b ON b.file_id = f.id AND b.kind = 'blake3'
                WHERE f.state = 'present' AND r.enabled = 1 AND f.size >= :min AND (:members OR f.container_id = 0)),
            keys AS (SELECT img FROM live GROUP BY img HAVING COUNT(DISTINCT full) > 1)
            SELECT live.* FROM live JOIN keys USING (img) ORDER BY live.img, live.size DESC, live.id"""
    return [dict(r) for r in conn.execute(sql, {"min": 100, "members": int(members)})]


def _with_photos(path, seed):
    c = _index(path, seed)
    rnd = random.Random(seed)
    with db.Tx(c):
        # a real full hash is never shared by two sizes (a group's key is the hash alone)
        c.execute("UPDATE hashes SET value = CAST(value || ':' || (SELECT size FROM files WHERE id = file_id) AS BLOB) "
                  "WHERE kind = 'blake3'")
        # same image data, other bytes: some files with a full hash share an image hash
        c.execute("INSERT INTO hashes(file_id, kind, value) SELECT file_id, 'img_exact', "
                  "CAST('i' || (file_id % ?) AS BLOB) FROM hashes WHERE kind = 'blake3'", (rnd.randrange(40, 90),))
    return c


def _groups(conn, method: str) -> list[tuple]:
    return conn.execute("SELECT g.key, g.size, g.file_count, g.copies, g.wasted, g.category, "
                        "group_concat(m.file_id) FROM groups g JOIN group_members m ON m.group_id = g.id "
                        "WHERE g.method = ? GROUP BY g.id ORDER BY g.key", (method,)).fetchall()


@pytest.mark.parametrize("seed", range(4))
@pytest.mark.parametrize("partial", [False, True])
@pytest.mark.parametrize("members", [True, False])
def test_the_groups_are_the_same_as_before(tmp_path, seed, partial, members):
    c = _with_photos(tmp_path / "i.db", seed)
    for kind, method, fn in (("blake3", "exact", engine.rebuild_exact_groups),
                             ("img_exact", "image", engine.rebuild_image_groups)):
        only = ({bytes(v) for (v,) in c.execute("SELECT value FROM hashes WHERE kind = ? AND file_id % 3 = 0", (kind,))}
                if partial else None)
        if only is not None:
            engine._fill_only(c, only)
        want = _old(c, kind, partial, members)
        fn(c, 100, members=members, only=only)
        got = [m for g in _groups(c, method) for m in g[6].split(",")]
        assert want, method
        assert sorted(got, key=int) == sorted((str(r["id"]) for r in want), key=int), method


def _plan(conn, fn, **kw) -> list[tuple]:
    plan: list[tuple] = []
    real = conn.execute

    class Spy:
        in_transaction = False

        def execute(self, sql, args=()):
            if sql.lstrip().startswith("WITH"):
                plan.extend(real("EXPLAIN QUERY PLAN " + sql, args).fetchall())
            return real(sql, args)

        def executemany(self, *a):
            return conn.executemany(*a)
    fn(Spy(), 100, **kw)
    return plan


def _files_in_hash_order(plan: list[tuple]) -> list[tuple]:
    """A file fetched by id in the same loop that walks the hash index: one
    seek per file on a hard disk."""
    by_parent: dict[int, list[str]] = {}
    for r in plan:
        by_parent.setdefault(r[1], []).append(r[3])
    return [p for p, rows in by_parent.items()
            if any(d.startswith("SEARCH f USING INTEGER PRIMARY KEY") for d in rows)
            and any("hashes_kind_value" in d or d.startswith("SCAN o") for d in rows)]


@pytest.mark.parametrize("fn", [engine.rebuild_exact_groups, engine.rebuild_image_groups])
@pytest.mark.parametrize("partial", [False, True])
def test_files_are_not_fetched_in_hash_order(tmp_path, fn, partial):
    c = _with_photos(tmp_path / "i.db", 0)
    only = {b"p1", b"p2"} if partial else None
    plan = _plan(c, fn, only=only)
    assert plan
    assert not _files_in_hash_order(plan), plan


def test_a_locked_index_does_not_stop_saving_the_jobs_progress_and_log(unraid, monkeypatch):
    """Steve's container log, 2026-12-13: "progress persist failed ... database
    is locked" while the job rebuilt the groups; that ended the saving loop, so
    nothing more of the job's progress or log reached the index until it ended."""
    import sqlite3
    import threading

    from deedoop import worker as worker_mod
    w = worker_mod.Worker(unraid)
    monkeypatch.setattr(worker_mod, "ARRAY_PERSIST_SECONDS", 0.05)
    monkeypatch.setattr(worker_mod, "PERSIST_SECONDS", 0.05)
    c = db.connect(unraid.db_path)
    job = db.enqueue_job(c, "scan")
    real_add = db.add_log
    fails = {"n": 2}

    def add_log(conn, job_id, lines):
        if lines and fails["n"]:
            fails["n"] -= 1
            raise sqlite3.OperationalError("database is locked")
        real_add(conn, job_id, lines)
    monkeypatch.setattr(worker_mod.db, "add_log", add_log)
    w.status.reset(job=job, type="scan", phase="walk")
    w.status.log("info", "before the lock")
    stop = threading.Event()
    t = threading.Thread(target=w._persist, args=(job, stop))
    t.start()
    try:
        for _ in range(200):
            if c.execute("SELECT COUNT(*) FROM scan_log WHERE job_id = ?", (job,)).fetchone()[0]:
                break
            threading.Event().wait(0.02)
        w.status.log("info", "after the lock")
        for _ in range(200):
            if c.execute("SELECT COUNT(*) FROM scan_log WHERE job_id = ?", (job,)).fetchone()[0] >= 2:
                break
            threading.Event().wait(0.02)
    finally:
        stop.set()
        t.join(5)
    got = [m for (m,) in c.execute("SELECT message FROM scan_log WHERE job_id = ? ORDER BY id", (job,))]
    assert fails["n"] == 0
    assert [m for m in got if "lock" in m] == ["before the lock", "after the lock"]
