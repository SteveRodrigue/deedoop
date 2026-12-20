"""Accounts, sessions, sign-in throttling, the security log and the settings
live in a small database of their own (found on a cold array disk, 2026-12-07:
a scan batch held the index's write lock for over a minute and every form,
which first writes the security log, failed with "database is locked")."""

import threading
import time

from deedoop import auth, db


def test_forms_write_while_a_scan_holds_the_index(unraid, conn):
    holder = db.connect(unraid.db_path)
    holder.execute("BEGIN IMMEDIATE")  # a scan batch writing to the index
    try:
        c = db.connect(unraid.db_path)
        c.execute("PRAGMA busy_timeout=100")
        started = time.monotonic()
        auth.event(c, "change", "admin", "10.0.0.1", "POST /setup")
        db.set_settings(c, {"min_size": 2048})
        assert time.monotonic() - started < 1
        assert db.get_settings(c)["min_size"] == 2048
        c.close()
    finally:
        holder.execute("ROLLBACK")


def test_jobs_never_lock_the_web_database(unraid, conn):
    job = db.connect(unraid.db_path)
    db.get_settings(job)  # a job reads the settings
    with db.Tx(job):      # and writes the index
        job.execute("INSERT INTO benchmarks(created_at, result) VALUES (0, 'x')")
        done = threading.Event()

        def form():
            w = db.connect(unraid.db_path)
            db.web(w).execute("PRAGMA busy_timeout=100")
            auth.event(w, "change", "admin", "", "")
            w.close()
            done.set()

        t = threading.Thread(target=form)
        t.start()
        t.join(5)
        assert done.is_set()


def test_an_older_index_moves_its_accounts_and_settings_once(tmp_path):
    path = tmp_path / "deedoop.db"
    db.init(path)
    c = db.connect(path)
    auth.create_admin(c, "owner", "a long enough password 1")
    db.set_settings(c, {"min_size": 777})
    auth.event(c, "signin", "owner", "10.0.0.2")
    # as 0.41 left it: the same tables, with these rows, in the index itself
    w = db.web(c)
    rows = {t: w.execute(f"SELECT * FROM {t}").fetchall() for t in db.WEB_TABLES}  # noqa: S608 - fixed names
    for t in ("users", "login_attempts", "lockouts", "security_log", "settings", "sessions"):
        sql = w.execute("SELECT sql FROM sqlite_schema WHERE name = ?", (t,)).fetchone()[0]
        c.execute(sql)
        for r in rows[t]:
            c.execute(f"INSERT INTO {t} VALUES ({','.join('?' * len(r))})", tuple(r))  # noqa: S608 - fixed names
    c.close()
    db.web_path(path).unlink()
    db._web_ready.clear()
    db.init(path)
    c = db.connect(path)
    there = {r[0] for r in c.execute("SELECT name FROM sqlite_schema WHERE type = 'table'")}
    assert not there & set(db.WEB_TABLES)
    assert db.get_settings(c)["min_size"] == 777
    assert auth.the_admin(c)["username"] == "owner"
    assert any(r["event"] == "signin" for r in auth.recent_events(c))
    c.close()


def test_settings_cache_invalidates_across_connections_and_same_connection(unraid):
    c1 = db.connect(unraid.db_path)
    c2 = db.connect(unraid.db_path)
    try:
        assert db.get_settings(c1)["min_size"] == db.DEFAULT_SETTINGS["min_size"]
        db.set_settings(c2, {"min_size": 12345})
        assert db.get_settings(c1)["min_size"] == 12345
        db.set_settings(c1, {"min_size": 67890})
        assert db.get_settings(c1)["min_size"] == 67890
        s = db.get_settings(c1)
        s["shares"].append("Mutated")
        assert db.get_settings(c1)["shares"] == []
    finally:
        c1.close()
        c2.close()
