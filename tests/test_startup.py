"""The web UI answers at once after an update, even while the database is being
upgraded (found live: a 6.7 GB write-ahead log and new indexes on ~2M files kept
the server from listening for many minutes, and deedoop looked dead)."""

import logging
import os
import sqlite3
import threading
import time

from fastapi import FastAPI
from fastapi.testclient import TestClient

from deedoop import auth, db
from deedoop.web.startup import StartupGate


def test_waiting_page_until_the_database_is_ready_then_the_app():
    release, stopped = threading.Event(), []
    inner = FastAPI()

    @inner.get("/")
    def home():
        return {"ok": True}

    def prepare():
        release.wait(10)
        return inner

    gate = StartupGate(prepare, shutdown=lambda: stopped.append(True))
    with TestClient(gate) as client:
        r = client.get("/")
        assert r.status_code == 503 and "getting its database ready" in r.text
        assert 'http-equiv="refresh"' in r.text and "<script" not in r.text
        assert r.headers["content-security-policy"].startswith("default-src 'none'")
        assert client.get("/healthz").status_code == 200  # Docker: starting, not unhealthy
        assert client.post("/scan/start").status_code == 503  # nothing reaches the app yet
        logging.getLogger("deedoop.db").warning("Upgrading the database from version 10 to 11 <b>")
        logging.getLogger("deedoop.auth").warning("setup code: ABCD")  # never on this page (SC8)
        page = client.get("/").text
        assert "Now: Upgrading the database from version 10 to 11 &lt;b&gt;" in page and "ABCD" not in page
        release.set()
        assert gate.ready.wait(10)
        assert client.get("/").json() == {"ok": True}
    assert stopped == [True]


def test_a_failed_start_says_so_on_healthz():
    def prepare():
        raise sqlite3.DatabaseError("file is not a database")

    gate = StartupGate(prepare)
    with TestClient(gate) as client:
        assert gate.ready.wait(10)
        assert client.get("/healthz").status_code == 500
        assert client.get("/").status_code == 503


def test_init_folds_a_large_write_ahead_log_in_and_logs_each_step(tmp_path, caplog, monkeypatch):
    path = tmp_path / "deedoop.db"
    db.init(path)
    c = db.connect(path)
    c.execute("PRAGMA wal_autocheckpoint=0")
    c.execute("CREATE TABLE junk (x BLOB)")
    c.execute("BEGIN")
    c.executemany("INSERT INTO junk VALUES (?)", [(os.urandom(4000),) for _ in range(1000)])
    c.execute("COMMIT")
    monkeypatch.setattr(db, "WAL_SIZE_LIMIT", 1 << 20)
    assert os.path.getsize(str(path) + "-wal") > 1 << 20
    # keep this connection open, as a crashed container would leave the log behind
    with caplog.at_level(logging.WARNING, logger="deedoop.db"):
        c.execute("DROP TABLE summaries")  # one upgrade still to run
        c.execute("DROP INDEX sp_dist")
        c.execute("DROP INDEX media_pairs_score")
        c.execute("DROP TABLE notices")
        for t in ("similar_pairs", "media_pairs"):  # Review sort keys (review_sort.py)
            keys = ("size", "name", "folder", "date")
            for k in keys:
                c.execute(f"DROP INDEX {db.review_sort.prefix(t)}_{k}")
            for k in keys:
                c.execute(f"ALTER TABLE {t} DROP COLUMN sort_{k}")
        c.execute("ALTER TABLE archives DROP COLUMN unstored")  # later upgrades
        c.execute("ALTER TABLE archives DROP COLUMN resume_at")
        c.execute("PRAGMA user_version=11")
        db.init(path)
    text = caplog.text
    assert "Folding the" in text and "Write-ahead log folded in" in text
    assert "Upgrading the database from version 11" in text
    assert os.path.getsize(str(path) + "-wal") < 1 << 20
    c.close()


# -- after a crash or stop in the middle of a scan (v0.13.3) ------------------------
# Found live: after a restart the scan resumes and writes, and the first page's
# session check waited for its write lock inside the server's event loop, so
# every request, even /healthz, hung until the scan's commit was done.


def _stale_session(cfg):
    c = db.connect(cfg.db_path)
    try:
        db.web(c).execute("UPDATE sessions SET last_seen = last_seen - 600")  # last visit before the restart
    finally:
        c.close()


def test_a_scan_holding_the_write_lock_does_not_freeze_the_web_ui(unraid):
    from tests.test_web import make_client

    with make_client(unraid) as client:
        _stale_session(unraid)
        scan = db.connect(unraid.db_path)
        scan.execute("BEGIN IMMEDIATE")  # the resumed scan's batch commit
        took = {}

        def page():
            t0 = time.monotonic()
            took["page"] = (client.get("/").status_code, time.monotonic() - t0)

        t = threading.Thread(target=page)
        t.start()
        time.sleep(0.5)
        t0 = time.monotonic()
        assert client.get("/healthz").status_code == 200
        took["healthz"] = time.monotonic() - t0
        t.join(10)
        scan.execute("COMMIT")
        scan.close()
        t.join(10)
    assert took["healthz"] < 1.5, took
    assert took["page"][0] == 200 and took["page"][1] < 2, took


def test_noting_a_visit_never_waits_for_the_write_lock(unraid):
    c = db.connect(unraid.db_path)
    uid = auth.create_admin(c, "admin", "correct horse battery staple")
    token = auth.new_session(c, uid, "1.2.3.4", "test")
    _stale_session(unraid)
    scan = db.connect(unraid.db_path)
    scan.execute("BEGIN IMMEDIATE")
    try:
        t0 = time.monotonic()
        assert auth.load_session(c, token) is not None  # still signed in
        assert time.monotonic() - t0 < 1
    finally:
        scan.execute("ROLLBACK")
        scan.close()
    assert auth.load_session(c, token) is not None
    assert db.web(c).execute("SELECT last_seen FROM sessions").fetchone()[0] > time.time() - 5  # noted once free
    c.close()


def test_a_failed_start_says_what_to_do_without_the_raw_error():
    def prepare():
        raise sqlite3.DatabaseError("database disk image is malformed: /config/secret/path")

    gate = StartupGate(prepare)
    with TestClient(gate) as client:
        assert gate.ready.wait(10)
        r = client.get("/")
        assert r.status_code == 503 and "could not open its database" in r.text
        assert "is damaged" in r.text and "/config/secret/path" not in r.text  # SC8
        assert 'content="30"' in r.text and "getting its database ready" not in r.text


def test_a_long_upgrade_shows_its_part_activity_and_latest_log_lines(monkeypatch):
    """Steve, 2026-12-16: the page said only the step's name for hours. It now
    shows the part running, what the upgrade read and wrote, whether it waits
    for the server, and its last log lines: all from memory (SC8: only the
    upgrade's own loggers)."""
    from deedoop import db, indexpace

    release = threading.Event()
    gate = StartupGate(lambda: (release.wait(10), FastAPI())[1])
    monkeypatch.setattr(db, "PROGRESS", db.Progress(step=1, steps=1, label="Making the similar-photo pairs smaller"))
    db.PROGRESS.detail, db.PROGRESS.detail_started = "Building index 3 of 6 (sp_size)", time.monotonic() - 125
    monkeypatch.setattr(indexpace, "activity", lambda: {
        "read": 1_500_000_000, "written": 300_000_000, "rate": 2_000_000, "slept": 600.0,
        "calm_wait": {"seconds": 30.0, "why": "programs all waiting for the disks 55% of the time"}})
    with TestClient(gate) as client:
        for i in range(12):
            logging.getLogger("deedoop.db").warning("line %d <i>", i)
        logging.getLogger("deedoop.indexpace").warning("The server is struggling")
        logging.getLogger("deedoop.auth").warning("setup code: ABCD")
        page = client.get("/").text
        release.set()
    assert "Step 1 of 1: Making the similar-photo pairs smaller" in page
    assert "Building index 3 of 6 (sp_size) (for 2 min" in page
    assert "read 1.5 GB and written 300.0 MB" in page and "/s over the last minute" in page
    assert "paused 10 min" in page and "waiting for the server to calm down" in page
    assert "Latest from the log" in page and "line 11 &lt;i&gt;" in page and "The server is struggling" in page
    assert "Latest from the log" in page and "line 11 &lt;i&gt;" in page
    assert "line 4 " not in page  # the last eight lines only
    assert "ABCD" not in page


def test_connect_temp_store_uses_memory_for_normal_connections(tmp_path):
    """Normal connections (paced and web) keep SQLite temp B-trees in MEMORY (2)
    so indexpace never bills /tmp syscalls as array-disk parity writes. Large
    upgrade index builds (_lean_pairs) explicitly switch to FILE on disk."""
    path = tmp_path / "deedoop.db"
    db.init(path)
    paced = db.connect(path, paced=True)
    web_conn = db.connect(path, paced=False)
    try:
        assert paced.execute("PRAGMA temp_store").fetchone()[0] == 2
        assert web_conn.execute("PRAGMA temp_store").fetchone()[0] == 2
    finally:
        paced.close()
        web_conn.close()


def test_pool_close_closes_sibling_web_connections(unraid):
    """M5: Pool.close() must close sibling WebConn connections via Conn.close."""
    import pytest

    pool = db.Pool(unraid.db_path)
    c = pool.get()
    side = db.web(c)
    c.close()  # returned to pool._idle with side attached
    pool.close()
    with pytest.raises(sqlite3.ProgrammingError):
        c.execute("SELECT 1")
    with pytest.raises(sqlite3.ProgrammingError):
        side.execute("SELECT 1")


def test_startup_gate_head_and_shutdown_during_prepare():
    """M5: HEAD requests receive an empty body, and shutdown during prepare()
    still runs _shutdown() + app.state.close_pool() once prepare() finishes."""
    import asyncio

    started = threading.Event()
    release = threading.Event()
    events = []
    inner = FastAPI()
    inner.state.close_pool = lambda: events.append("pool_closed")

    def prepare():
        started.set()
        release.wait(10)
        return inner

    gate = StartupGate(prepare, shutdown=lambda: events.append("worker_stopped"))

    async def call_head(path: str):
        sent = []
        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}
        async def send(msg):
            sent.append(msg)
        await gate({"type": "http", "method": "HEAD", "path": path}, receive, send)
        return sent

    head_health = asyncio.run(call_head("/healthz"))
    assert head_health[0]["status"] == 200 and head_health[1]["body"] == b""
    head_wait = asyncio.run(call_head("/"))
    assert head_wait[0]["status"] == 503 and head_wait[1]["body"] == b""

    async def run_lifespan_shutdown_early():
        inbox = asyncio.Queue()
        outbox = asyncio.Queue()
        await inbox.put({"type": "lifespan.startup"})
        task = asyncio.create_task(gate({"type": "lifespan"}, inbox.get, outbox.put))
        msg = await outbox.get()
        assert msg["type"] == "lifespan.startup.complete"
        await asyncio.to_thread(started.wait, 5)
        await inbox.put({"type": "lifespan.shutdown"})
        msg2 = await outbox.get()
        assert msg2["type"] == "lifespan.shutdown.complete"
        await task

    asyncio.run(run_lifespan_shutdown_early())
    assert events == []
    release.set()
    assert gate.ready.wait(10)
    assert events == ["worker_stopped", "pool_closed"]
