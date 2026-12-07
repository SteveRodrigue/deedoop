"""A second browser stays quick while a scan runs (found live: Steve started a
scan on his PC, then opened deedoop on his phone to watch it, and the phone
waited seconds to a minute for each page; the index is on a busy array disk).

Reproduced on a 1.9M-file index on a disk throttled to 150 reads/s, with a
scan reading and writing: each page and each status-bar poll opened three or
four new database connections, a phone signing in made every count be worked
out again, two counts ran at once, the first Dashboard started ffmpeg, and
Browse walked a big folder's subfolders again on every visit."""

import sqlite3
import threading
import time

from deedoop import av, db, queries, summaries
from tests.test_summaries import _file, _root
from tests.test_web import make_client

# -- connections are kept and reused --------------------------------------------------


def test_pool_hands_back_the_same_connection(unraid):
    pool = db.Pool(unraid.db_path, size=2)
    c = pool.get()
    c.execute("SELECT 1").fetchone()
    c.close()
    assert pool.get() is c  # kept, not closed
    c.close()
    pool.close()
    try:
        c.execute("SELECT 1")
        raise AssertionError("the pool's close must close its idle connections")
    except sqlite3.ProgrammingError:
        pass


def test_pool_never_hands_a_transaction_to_the_next_request(unraid):
    pool = db.Pool(unraid.db_path)
    c = pool.get()
    c.execute("BEGIN")
    c.execute("INSERT INTO benchmarks(created_at, result) VALUES (0, 'x')")
    c.close()  # a page that failed half-way
    other = pool.get()
    assert other is not c and not other.in_transaction
    assert other.execute("SELECT COUNT(*) FROM benchmarks WHERE result = 'x'").fetchone()[0] == 0
    other.close()
    pool.close()


def test_pool_keeps_at_most_size_idle_connections(unraid):
    pool = db.Pool(unraid.db_path, size=2)
    conns = [pool.get() for _ in range(4)]
    for c in conns:
        c.close()
    assert len(pool._idle) == 2
    pool.close()


def test_status_polls_reuse_connections(unraid, monkeypatch):
    opened = []
    real = db.connect

    def counting(path, *a, **kw):
        if threading.current_thread().name.startswith("AnyIO"):  # requests, not the worker
            opened.append(path)
        return real(path, *a, **kw)

    with make_client(unraid) as client:
        c = real(unraid.db_path)
        c.execute("INSERT INTO jobs(type, state, created_at, started_at) VALUES ('scan', 'running', 1, 1)")
        c.close()
        for _ in range(3):  # warm up: the pool fills
            assert client.get("/partials/status").status_code == 200
        monkeypatch.setattr(db, "connect", counting)
        for _ in range(20):
            assert client.get("/partials/status").status_code == 200
            assert client.get("/partials/jobbar").status_code == 200
    assert len(opened) == 0, f"{len(opened)} new connections for 40 polls"


# -- signing in is not a change ---------------------------------------------------------


def test_signing_in_does_not_outdate_the_counts(unraid):
    with make_client(unraid) as client:
        sums = client.app.state.summaries
        before = sums._rev
        client.post("/login", data={"username": "admin", "password": "correct horse battery staple"})
        assert sums._rev == before
        client.post("/marks/reviewed")  # a real change still does
        assert sums._rev > before


def test_one_background_count_at_a_time():
    assert summaries.WORKERS == 1


# -- no ffmpeg on a page load ---------------------------------------------------------


def test_media_tools_are_asked_once_even_by_pages_at_the_same_time(monkeypatch):
    calls = []

    def slow_ffmpeg(args, timeout):
        calls.append(args)
        time.sleep(0.2)
        return b" E chromaprint      Chromaprint\n"

    monkeypatch.setattr(av, "_chromaprint", None)
    monkeypatch.setattr(av, "_run", slow_ffmpeg)
    out = []
    threads = [threading.Thread(target=lambda: out.append(av.chromaprint_available())) for _ in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert out == [True] * 5 and len(calls) == 1


def test_the_app_asks_for_the_media_tools_when_it_starts(unraid, monkeypatch):
    asked = threading.Event()
    monkeypatch.setattr(av, "chromaprint_available", lambda: asked.set() or False)
    with make_client(unraid):
        assert asked.wait(5)


# -- Browse remembers a folder's subfolders -------------------------------------------


def test_browse_lists_a_folder_once_until_a_job_changes_the_files(unraid, conn, monkeypatch):
    rid = _root(conn)
    for i in range(3):
        _file(conn, rid, f"{i}.jpg", d=f"2014/{i:02}")
    walks = []
    real = queries._child_dirs
    monkeypatch.setattr(queries, "_child_dirs", lambda c, r, p: walks.append(p) or real(c, r, p))
    assert queries.child_dirs(conn, rid, "2014/") == {"00", "01", "02"}
    assert queries.child_dirs(conn, rid, "2014/") == {"00", "01", "02"}
    assert len(walks) == 1  # the second visit, or a second browser, reads nothing

    _file(conn, rid, "x.jpg", d="2014/03")
    job = db.enqueue_job(conn, "scan")  # only jobs add, move or remove files
    assert queries.child_dirs(conn, rid, "2014/") == {"00", "01", "02", "03"}
    assert len(walks) == 2

    conn.execute("UPDATE jobs SET state = 'running' WHERE id = ?", (job,))
    queries.child_dirs(conn, rid, "2014/")
    assert len(walks) == 2
    monkeypatch.setattr(queries, "CHILD_DIRS_SECONDS", 0.0)
    queries.child_dirs(conn, rid, "2014/")  # while it runs, read again every few minutes
    assert len(walks) == 3


