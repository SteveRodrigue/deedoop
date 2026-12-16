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


def test_a_new_index_gives_space_back_a_little_at_a_time(unraid, monkeypatch):
    monkeypatch.setattr(compact, "MIN_FREE_BYTES", 1 << 20)
    assert _stats(unraid.db_path)[0]["auto_vacuum"] == 2  # set when it was made: no full rewrite ever needed
    _fill(unraid.db_path)
    _drop_most(unraid.db_path)
    grown, _ = _stats(unraid.db_path)
    res = Compactor(unraid.db_path).run_once()
    assert res["done"] == "reclaim"
    final, ok = _stats(unraid.db_path)
    assert ok == "ok" and final["free"] == 0 and final["size"] < grown["size"] / 3
    wal = str(unraid.db_path) + "-wal"
    assert not os.path.exists(wal) or os.path.getsize(wal) < 1 << 20  # the log is folded in and cut back


def _old_index(path):
    """An index from before incremental compaction: auto_vacuum off."""
    c = db.connect(path)
    c.execute("PRAGMA auto_vacuum=NONE")
    c.execute("VACUUM")
    c.close()


def test_an_old_index_is_never_rewritten_whole(unraid, monkeypatch):
    """Converting it took one full VACUUM, written back in one step SQLite
    cannot pause: at full speed on an array disk (Steve, 2026-12-16). Its free
    pages are left for later writes."""
    monkeypatch.setattr(compact, "MIN_FREE_BYTES", 1 << 20)
    _old_index(unraid.db_path)
    _fill(unraid.db_path)
    _drop_most(unraid.db_path)
    before, _ = _stats(unraid.db_path)
    assert before["auto_vacuum"] == 0 and before["free"] > 10 << 20
    res = Compactor(unraid.db_path).run_once()
    assert res["done"] is None and "reused by later writes" in res["why"]
    after, _ = _stats(unraid.db_path)
    assert after["size"] == before["size"] and after["auto_vacuum"] == 0
    assert not hasattr(Compactor, "_convert")


def test_nothing_to_give_back_does_nothing(unraid):
    c = db.connect(unraid.db_path)
    c.execute("PRAGMA auto_vacuum=INCREMENTAL")
    c.execute("VACUUM")
    c.close()
    assert Compactor(unraid.db_path).run_once()["done"] is None


def test_make_way_stops_a_compaction_at_once(unraid, monkeypatch):
    monkeypatch.setattr(compact, "MIN_FREE_BYTES", 1 << 20)
    monkeypatch.setattr(compact, "STEP_PAGES", 16)
    _fill(unraid.db_path, rows=20000, blob=3000)
    _drop_most(unraid.db_path)
    before, _ = _stats(unraid.db_path)
    started = threading.Event()

    class Slow(Compactor):
        def _reclaim(self, conn):
            def tick():
                started.set()
                time.sleep(0.001)  # a slow disk
                return 0
            conn.set_progress_handler(tick, 100)
            return super()._reclaim(conn)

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
    assert ok == "ok" and before["size"] - after["size"] < before["free"]  # stopped part-way, nothing broken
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


def test_the_index_is_never_rewritten_for_the_order_of_its_pages():
    """0.41 rewrote the whole index (a full VACUUM) when its pages had come
    apart, to read faster: a trick for speed that rewrote 1 GB on the array.
    Removed (CLAUDE.md, Safe first): a converted index with no free space is
    left alone."""
    assert compact.plan({"size": 1 << 30, "free": 0, "auto_vacuum": 2, "order": 0.1}, 10 << 30)[0] is None
    assert not hasattr(compact, "in_order")
