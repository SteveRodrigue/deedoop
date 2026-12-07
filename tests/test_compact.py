"""Compacting the index gives space back only while nothing else runs, and
anything that writes stops it at once (compact.py)."""

import os
import threading
import time

from deedoop import compact, db
from deedoop.compact import Compactor
from deedoop.worker import Worker
from tests.conftest import write


def _fill(path, rows=6000, blob=2000, tag="a"):
    c = db.connect(path)
    with db.Tx(c):
        c.execute("INSERT OR IGNORE INTO roots(id, path, disk, user_path, created_at) VALUES (1, '/x', 'disk1', 'x', 0)")
        c.executemany("INSERT INTO files(root_id, dir, name, size, mtime_ns, dev, inode, nlink, ext, last_seen_run) "
                      "VALUES (1, 'd', ?, 1, 0, 1, ?, 1, 'bin', 1)", [(f"{tag}{i}", i) for i in range(rows)])
        c.execute("INSERT OR IGNORE INTO hashes(file_id, kind, value) SELECT id, 'blake3', randomblob(?) FROM files",
                  (blob,))
    c.close()


def _drop_most(path):
    c = db.connect(path)
    with db.Tx(c):
        c.execute("DELETE FROM files WHERE id % 10 != 0")
    db.shrink_wal(c)
    c.close()


def _stats(path):
    c = db.connect(path)
    try:
        return compact.stats(c), c.execute("PRAGMA integrity_check").fetchone()[0]
    finally:
        c.close()


def test_one_full_compaction_then_a_little_at_a_time(unraid, monkeypatch):
    monkeypatch.setattr(compact, "MIN_FREE_BYTES", 1 << 20)
    monkeypatch.setattr(compact, "DEFRAG_BELOW", 0.0)  # the order of the pages: its own test below
    _fill(unraid.db_path)
    _drop_most(unraid.db_path)
    before, _ = _stats(unraid.db_path)
    assert before["auto_vacuum"] == 0 and before["free"] > 10 << 20
    res = Compactor(unraid.db_path).run_once()
    assert res["done"] == "convert"
    after, ok = _stats(unraid.db_path)
    assert ok == "ok" and after["auto_vacuum"] == 2 and after["free"] == 0
    assert after["size"] < before["size"] / 3
    wal = str(unraid.db_path) + "-wal"
    assert not os.path.exists(wal) or os.path.getsize(wal) < 1 << 20  # the log is folded in and cut back
    # from now on the free pages are handed back in small steps
    _fill(unraid.db_path, tag="b")
    _drop_most(unraid.db_path)
    grown, _ = _stats(unraid.db_path)
    res = Compactor(unraid.db_path).run_once()
    assert res["done"] == "reclaim"
    final, ok = _stats(unraid.db_path)
    assert ok == "ok" and final["free"] == 0 and final["size"] < grown["size"]


def test_nothing_to_give_back_does_nothing(unraid):
    c = db.connect(unraid.db_path)
    c.execute("PRAGMA auto_vacuum=INCREMENTAL")
    c.execute("VACUUM")
    c.close()
    assert Compactor(unraid.db_path).run_once()["done"] is None


def test_not_enough_disk_space_skips_the_full_compaction(unraid, monkeypatch):
    _fill(unraid.db_path)

    class Usage:
        free = 1 << 20

    monkeypatch.setattr(compact.shutil, "disk_usage", lambda p: Usage)
    res = Compactor(unraid.db_path).run_once()
    assert res["done"] is None and "free next to the index" in res["why"]
    assert _stats(unraid.db_path)[0]["auto_vacuum"] == 0


def test_make_way_stops_a_full_compaction_and_leaves_the_index_as_it_was(unraid):
    _fill(unraid.db_path, rows=20000, blob=3000)
    _drop_most(unraid.db_path)
    before, _ = _stats(unraid.db_path)
    started = threading.Event()

    class Slow(Compactor):
        def _convert(self, conn):
            def tick():
                started.set()
                time.sleep(0.001)  # a slow disk
                return 0
            conn.set_progress_handler(tick, 1000)
            return super()._convert(conn)

    comp = Slow(unraid.db_path)
    comp.last_activity -= compact.IDLE_SECONDS + 1
    assert comp.maybe_start()
    assert started.wait(10)
    t0 = time.monotonic()
    comp.make_way()
    comp.wait(10)
    assert not comp.running() and time.monotonic() - t0 < 5
    assert comp.last_result["done"] == "interrupted"
    after, ok = _stats(unraid.db_path)
    assert ok == "ok" and after["auto_vacuum"] == 0 and after["size"] == before["size"]
    # the write that asked goes through at once
    c = db.connect(unraid.db_path)
    c.execute("PRAGMA busy_timeout=1000")
    db.enqueue_job(c, "scan")
    c.close()


def test_it_waits_for_a_quiet_spell(unraid):
    comp = Compactor(unraid.db_path)
    assert not comp.maybe_start()  # something just happened (deedoop started)
    comp.last_activity -= compact.IDLE_SECONDS + 1
    comp.make_way()  # a form was sent: the quiet spell starts again
    assert not comp.maybe_start()


def test_the_worker_never_compacts_while_a_job_waits_or_runs(unraid, monkeypatch):
    w = Worker(unraid)
    calls = []
    monkeypatch.setattr(w.compactor, "maybe_start", lambda: calls.append(1))
    c = db.connect(unraid.db_path)
    db.enqueue_job(c, "scan")
    w._housekeeping()
    assert calls == []
    c.execute("UPDATE jobs SET state = 'done'")
    c.close()
    w._housekeeping()
    assert calls == [1]


def test_a_job_makes_way_before_it_starts(unraid, monkeypatch):
    write(unraid.mnt / "disk1/Photos/a.jpg", b"a")
    w = Worker(unraid)
    order = []
    monkeypatch.setattr(w.compactor, "make_way", lambda: order.append("make_way"))
    c = db.connect(unraid.db_path)
    db.enqueue_job(c, "regroup")
    c.close()
    assert w._run_next()
    assert order and order[0] == "make_way"


def test_a_sent_form_makes_way_and_a_page_view_does_not(unraid, monkeypatch):
    from deedoop.benchmark import BenchConfig
    from deedoop.web.app import create_app
    from tests.conftest import ensure_admin
    from tests.test_web import SignedInClient

    ensure_admin(unraid)
    worker = Worker(unraid, BenchConfig(seconds_per_test=0.2, bytes_per_test=8 << 20, min_sample_file=1 << 20))
    with SignedInClient(create_app(unraid, worker=worker), unraid) as client:
        calls = []
        monkeypatch.setattr(worker.compactor, "make_way", lambda: calls.append(1))
        assert client.get("/setup").status_code == 200
        assert calls == []
        client.post("/setup/shares", data={"share": ["Photos"]})
        assert calls == [1]


def _scatter(path, rows=3000):
    """Files and their hashes written one by one, as scans do: their pages interleave."""
    c = db.connect(path)
    c.execute("INSERT OR IGNORE INTO roots(id, path, disk, user_path, created_at) VALUES (1, '/x', 'disk1', 'x', 0)")
    for i in range(rows):
        with db.Tx(c):
            fid = c.execute("INSERT INTO files(root_id, dir, name, size, mtime_ns, dev, inode, nlink, ext, last_seen_run) "
                            "VALUES (1, 'd', ?, 1, 0, 1, ?, 1, 'bin', 1)", (f"s{i}", 10_000 + i)).lastrowid
            c.execute("INSERT INTO hashes(file_id, kind, value) VALUES (?, 'blake3', randomblob(600))", (fid,))
    db.shrink_wal(c)
    c.close()


def test_scattered_pages_are_rewritten_in_order_when_quiet(unraid, monkeypatch):
    """Found on a 2M-file index on a slow disk (2026-12-07): a cold read of the
    files per disk took 86 s with the pages scattered by the way scans write
    them, 2.8 s after a VACUUM put them back in order."""
    monkeypatch.setattr(compact, "DEFRAG_TREES", ("files", "hashes"))
    c = db.connect(unraid.db_path)
    c.execute("PRAGMA auto_vacuum=INCREMENTAL")
    c.execute("VACUUM")
    c.close()
    _scatter(unraid.db_path)
    c = db.connect(unraid.db_path)
    try:
        assert compact.in_order(c) < compact.DEFRAG_BELOW
    finally:
        c.close()
    res = Compactor(unraid.db_path).run_once()
    assert res["done"] == "defragment"
    c = db.connect(unraid.db_path)
    try:
        assert compact.in_order(c) > 0.8
        assert c.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert c.execute("PRAGMA auto_vacuum").fetchone()[0] == 2
    finally:
        c.close()
    assert Compactor(unraid.db_path).run_once()["done"] is None  # in order now: nothing to do


def test_a_small_index_is_never_rewritten_for_its_order(unraid):
    c = db.connect(unraid.db_path)
    try:
        assert compact.in_order(c) == 1.0
    finally:
        c.close()
    assert compact.plan({"size": 1 << 30, "free": 0, "auto_vacuum": 2, "order": 0.9}, 10 << 30)[0] is None
    assert compact.plan({"size": 1 << 30, "free": 0, "auto_vacuum": 2, "order": 0.1}, 1 << 30)[0] is None  # no room
    assert compact.plan({"size": 1 << 30, "free": 0, "auto_vacuum": 2, "order": 0.1}, 10 << 30)[0] == "defragment"


def test_an_index_kept_in_ram_is_never_rewritten_for_its_order(unraid, monkeypatch):
    """In RAM there are no seeks to save (ramindex.py); its saved copy comes out in order anyway."""
    monkeypatch.setattr(compact, "DEFRAG_TREES", ("files", "hashes"))
    c = db.connect(unraid.db_path)
    c.execute("PRAGMA auto_vacuum=INCREMENTAL")
    c.execute("VACUUM")
    c.close()
    _scatter(unraid.db_path)
    assert Compactor(unraid.db_path, in_ram=True).run_once()["done"] != "defragment"
