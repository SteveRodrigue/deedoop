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
