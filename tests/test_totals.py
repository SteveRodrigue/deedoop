"""Page totals are saved by the jobs that change them and only read by the
pages (found live, 2026-12-06: on ~1.9M files on an array disk the pages
recounted in the background after every click, every restart and every few
minutes of a job, 19 to 29 minutes each, and never looked finished)."""

import os
import sqlite3

from deedoop import db, queries, totals
from deedoop.benchmark import BenchConfig
from deedoop.control import Control, Status
from deedoop.worker import execute
from tests.conftest import write
from tests.test_web import make_client

HEAVY = ("index_stats", "wasted_by_category", "per_disk", "root_counts", "same_path_on_two_disks", "file_errors")


def _run(cfg, job_type: str, params: dict | None = None) -> tuple[str, int]:
    c = db.connect(cfg.db_path)
    try:
        jid = db.enqueue_job(c, job_type, params)
        job = dict(c.execute("SELECT * FROM jobs WHERE id = ?", (jid,)).fetchone())
    finally:
        c.close()
    state, error, _ = execute(cfg, BenchConfig(), job, params or {}, Control(), Status())
    assert state == "done", error
    return state, jid


def _hoard(m):
    data = os.urandom(200_000)
    write(m / "disk1/Photos/IMG_1.jpg", data)
    write(m / "disk2/Photos/IMG_1.jpg", data)  # also the same path on two disks
    write(m / "disk1/Photos/other.bin", os.urandom(150_000))


def _no_heavy_counts(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("a page counted the index")

    for name in HEAVY:
        monkeypatch.setattr(queries, name, boom)


def test_pages_never_count_before_the_first_scan(unraid, monkeypatch):
    _no_heavy_counts(monkeypatch)
    with make_client(unraid) as client:
        for path in ("/", "/duplicates", "/same-path", "/setup", "/login", "/api/status"):
            assert client.get(path).status_code == 200, path
        text = client.get("/").text
        assert "No totals yet: they are saved when the first scan ends." in text
        assert "being worked out" not in text and "Working out the numbers" not in text
        assert 'hx-trigger="load delay:2s"' not in text  # the page does not fetch itself again


def test_a_scan_saves_the_totals_and_the_pages_only_read_them(unraid, monkeypatch):
    _hoard(unraid.mnt)
    with make_client(unraid) as client:
        client.post("/setup/shares", data={"share": "Photos"})
        _, jid = _run(unraid, "scan")
        c = db.connect(unraid.db_path)
        dash = totals.read(c, "dashboard")
        c.close()
        assert dash.job_type == "scan" and dash.job_id == jid
        assert dash.value["stats"]["files"] == 3 and dash.value["stats"]["groups"] == 1
        _no_heavy_counts(monkeypatch)  # from here on, no page may count
        text = client.get("/").text
        assert f"As of\n  Scan #{jid}," in text or f"Scan #{jid}" in text
        assert "being worked out" not in text
        checks = client.get("/same-path").text
        assert "IMG_1.jpg" in checks and "disk1, disk2" in checks
        assert client.get("/duplicates").status_code == 200
        assert client.get("/api/status").json()["stats"]["files"] == 3


def test_clicks_and_restarts_keep_the_totals(unraid, monkeypatch):
    """A dismissed notice, a saved setting and a restart used to set off a
    recount of the whole index each."""
    _hoard(unraid.mnt)
    with make_client(unraid) as client:
        client.post("/setup/shares", data={"share": "Photos"})
    _run(unraid, "scan")
    c = db.connect(unraid.db_path)
    before = totals.read(c, "dashboard")
    c.close()
    _no_heavy_counts(monkeypatch)
    with make_client(unraid) as client:  # a restart
        client.post("/setup/settings", data={"resume_after_restart": "1"})
        assert client.get("/").status_code == 200
    with make_client(unraid) as client:
        assert client.get("/").status_code == 200
    c = db.connect(unraid.db_path)
    after = totals.read(c, "dashboard")
    c.close()
    assert after == before


def test_recount_totals_in_setup(unraid):
    _hoard(unraid.mnt)
    with make_client(unraid) as client:
        client.post("/setup/shares", data={"share": "Photos"})
        _run(unraid, "scan")
        assert "Recount totals" in client.get("/setup").text
        r = client.post("/setup/recount", follow_redirects=False)
        assert r.status_code == 303 and "recount_started" in r.headers["location"]
        r = client.post("/setup/recount", follow_redirects=False)
        assert "recount_queued" in r.headers["location"]  # one at a time
    c = db.connect(unraid.db_path)
    job = dict(c.execute("SELECT * FROM jobs WHERE type = 'recount'").fetchone())
    c.close()
    state, _, _ = execute(unraid, BenchConfig(), job, {}, Control(), Status())
    assert state == "done"
    c = db.connect(unraid.db_path)
    dash = totals.read(c, "dashboard")
    c.close()
    assert dash.job_type == "recount" and dash.value["stats"]["files"] == 3


def test_numbers_saved_by_an_older_version_show_until_the_next_job(unraid):
    c = db.connect(unraid.db_path)
    c.execute("INSERT INTO summaries(key, sig, at, took, value) VALUES ('dashboard', 'ab12cd34.0:3:99', 1000, 5, ?)",
              ('{"stats": {"files": 7}, "by_cat": []}',))
    t = totals.read(c, "dashboard")
    c.close()
    assert t.ready and t.value["stats"]["files"] == 7 and t.job_type == "" and t.fresh


def test_a_failed_count_keeps_the_jobs_outcome(unraid, monkeypatch):
    def broken(c):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setitem(totals.COMPUTES, "checks", broken)
    _hoard(unraid.mnt)
    with make_client(unraid) as client:
        client.post("/setup/shares", data={"share": "Photos"})
    state, _ = _run(unraid, "scan")  # still done
    assert state == "done"
