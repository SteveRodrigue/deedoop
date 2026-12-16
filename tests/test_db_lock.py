"""The index waits for the write lock instead of failing a scan (v0.26.1).

A user's scan failed after 12 hours with "database is locked": with the index
on an array disk, another disk's batch of results or a write-ahead log copy
held the write lock for more than the minute a connection waited."""

import threading
import time

import pytest

from deedoop import db, worker


@pytest.fixture
def path(tmp_path):
    p = tmp_path / "index.db"
    db.init(p)
    yield p
    db.set_patience(60_000)


def timeout(conn) -> int:
    return conn.execute("PRAGMA busy_timeout").fetchone()[0]


def test_a_scan_process_waits_much_longer_for_the_write_lock(path):
    assert timeout(db.connect(path)) == 60_000  # the web pages: a minute at most
    assert worker.JOB_BUSY_MS >= 10 * 60_000
    db.set_patience(worker.JOB_BUSY_MS)
    conn = db.connect(path)
    assert timeout(conn) == worker.JOB_BUSY_MS
    # the short waits put back the job's patience, not a fixed minute
    assert db.try_write(conn, "UPDATE benchmarks SET result = result WHERE 0")
    db.shrink_wal(conn)
    assert timeout(conn) == worker.JOB_BUSY_MS


def test_a_writer_waits_past_a_short_hold_instead_of_failing(path):
    db.set_patience(5_000)
    holder, writer = db.connect(path), db.connect(path)
    holder.execute("BEGIN IMMEDIATE")
    done = threading.Event()

    def release():
        time.sleep(0.5)
        holder.execute("COMMIT")
        done.set()

    threading.Thread(target=release).start()
    with db.Tx(writer):
        writer.execute("INSERT INTO benchmarks(created_at, result) VALUES (0, 'x')")
    assert done.is_set()


def test_shrinking_the_log_copies_first_without_holding_writers(path):
    conn, reader, writer = db.connect(path), db.connect(path), db.connect(path)
    with db.Tx(writer):
        writer.execute("INSERT INTO benchmarks(created_at, result) VALUES (0, 'a')")
    # a reader on an older snapshot: the log can't be cut, and shrink says so at once
    reader.execute("BEGIN")
    reader.execute("SELECT COUNT(*) FROM benchmarks").fetchone()
    with db.Tx(writer):
        writer.execute("INSERT INTO benchmarks(created_at, result) VALUES (0, 'b')")
    started = time.monotonic()
    assert db.shrink_wal(conn) is False
    assert time.monotonic() - started < 1
    writer.execute("PRAGMA busy_timeout=0")
    with db.Tx(writer):  # nobody holds the write lock afterwards
        writer.execute("INSERT INTO benchmarks(created_at, result) VALUES (0, 'c')")
    reader.execute("COMMIT")
    assert db.shrink_wal(conn) is True
    assert (path.parent / "index.db-wal").stat().st_size == 0
