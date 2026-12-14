"""Page totals are saved by the jobs that change them and only read by the
pages (found live, 2026-12-06: on ~1.9M files on an array disk the pages
recounted in the background after every click, every restart and every few
minutes of a job, 19 to 29 minutes each, and never looked finished)."""

import os
import sqlite3
import time

from deedoop import db, queries, totals
from deedoop.benchmark import BenchConfig
from deedoop.control import Control, Status
from deedoop.worker import execute
from tests.conftest import write
from tests.test_similar import photos  # noqa: F401  (fixture)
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
    # Record the end as the worker does. Left queued, the job was run again by the
    # worker of the next make_client, and a Setup save made while that rerun was
    # going queued no regroup (it waits for no job): a failure only on slow runners.
    c = db.connect(cfg.db_path)
    try:
        with db.Tx(c):
            c.execute("UPDATE jobs SET state = ?, finished_at = ? WHERE id = ?", (state, time.time(), jid))
    finally:
        c.close()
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


# -- PR 2: marks and Review keep their own totals ----------------------------------------


def _fresh(cfg) -> dict:
    c = db.connect(cfg.db_path)
    try:
        return {"review": totals.review(c), "dashboard": totals.dashboard(c)["stats"],
                "method_counts": totals.method_counts(c)}
    finally:
        c.close()


def _saved(cfg) -> dict:
    c = db.connect(cfg.db_path)
    try:
        return {"review": totals.read(c, "review").value, "dashboard": totals.read(c, "dashboard").value["stats"],
                "method_counts": totals.read(c, "method_counts").value}
    finally:
        c.close()


def _same(cfg) -> None:
    saved, fresh = _saved(cfg), _fresh(cfg)
    assert saved["review"] == fresh["review"]
    assert saved["method_counts"]["similar"] == fresh["method_counts"]["similar"]
    for k in ("similar_groups", "similar_wasted", "similar_pending"):
        assert saved["dashboard"][k] == fresh["dashboard"][k], k


def test_review_decisions_keep_the_saved_counts_true_without_counting(unraid, conn, photos, monkeypatch):  # noqa: F811
    """Each decision changes the saved Review counts, the copies chosen for
    removal and the similar-photo numbers by what it covers, and they come
    out the same as counting everything again."""
    from deedoop import changes, similar

    _run(unraid, "scan")
    _same(unraid)
    with make_client(unraid) as client:
        _no_heavy_counts(monkeypatch)
        monkeypatch.setattr(similar, "counts", lambda *a, **k: (_ for _ in ()).throw(AssertionError("counted")))
        p1, p2 = similar.queue(conn, 8)[:2]
        for a, b, d in ((p1["a"], p1["b"], "keep_b"), (p2["a"], p2["b"], "later"),
                        (p2["a"], p2["b"], "remove_both"), (p1["a"], p1["b"], "not_dup")):
            assert client.post("/review/decide", data={"a": a, "b": b, "decision": d}).status_code == 200
            monkeypatch.undo()
            _same(unraid)
            _no_heavy_counts(monkeypatch)
            monkeypatch.setattr(similar, "counts", lambda *a, **k: (_ for _ in ()).throw(AssertionError("counted")))
        assert client.post("/review/undo", data={"a": p2["a"], "b": p2["b"]}).status_code == 200
        assert "Reviewed" in client.get("/review").text
        monkeypatch.undo()
        _same(unraid)
        assert changes.review_removals(conn, 8) == []


def test_the_changes_page_shows_review_choices_from_the_saved_count(unraid, conn, photos):  # noqa: F811
    from deedoop import similar

    _run(unraid, "scan")
    with make_client(unraid) as client:
        p = similar.queue(conn, 8)[0]
        client.post("/review/decide", data={"a": p["a"], "b": p["b"], "decision": "keep_a"})
        text = client.get("/changes").text
        assert "1 copy you chose not to keep in Review" in text
        assert "being worked out" not in text


def test_another_closeness_queues_a_similar_regroup(unraid, conn, photos):  # noqa: F811
    """The new closeness is applied by a job that rebuilds only the similar
    groups, the coverage and the Review counts, never inside the request."""
    _run(unraid, "scan")
    with make_client(unraid) as client:
        client.post("/review/threshold", data={"threshold": "3"})
        q = "SELECT COUNT(*) FROM jobs WHERE type = 'regroup' AND params LIKE '%similar%'"
        assert conn.execute(q).fetchone()[0] == 1
        client.post("/review/threshold", data={"threshold": "4"})  # one is enough while it waits
        assert conn.execute(q + " AND state = 'queued'").fetchone()[0] <= 1
        assert not conn.execute("SELECT 1 FROM jobs WHERE type = 'recount'").fetchone()


def test_the_marked_total_reads_only_the_marks(unraid, conn):
    """Found on a cold sim: the marked total looked up every marked file (a
    minute for 20,000 marks), and with no marks SQLite read every file."""
    from deedoop import changes

    _hoard(unraid.mnt)
    db.set_settings(conn, {"shares": ["Photos"]})
    _run(unraid, "scan")
    gid, keep = conn.execute("SELECT g.id, MIN(gm.file_id) FROM groups g JOIN group_members gm ON gm.group_id = g.id "
                             "WHERE g.method = 'exact' GROUP BY g.id").fetchone()
    assert changes.mark_group(conn, gid, keep) == 1
    assert changes.marks_summary(conn)["bytes"] == 200_000
    plan = " ".join(r[3] for r in conn.execute(
        "EXPLAIN QUERY PLAN SELECT COUNT(*), SUM(mk.size) FROM marks mk"))
    assert "files" not in plan
    # Upgrading fills in the size of marks made before it was kept.
    conn.execute("UPDATE marks SET size = 0")
    fill = next(m for m in db.MIGRATIONS if isinstance(m, str) and "SET size = COALESCE" in m)
    conn.execute(fill.strip().splitlines()[-1])
    assert changes.marks_summary(conn)["bytes"] == 200_000


def test_the_similar_regroup_job_moves_only_its_totals(unraid, conn, photos):  # noqa: F811
    _run(unraid, "scan")
    exact = conn.execute("SELECT id FROM groups WHERE method = 'exact' ORDER BY id").fetchall()
    db.set_settings(conn, {"similar_threshold": 0})
    _run(unraid, "regroup", {"similar": True})
    assert conn.execute("SELECT id FROM groups WHERE method = 'exact' ORDER BY id").fetchall() == exact
    assert totals.read(conn, "review").value["t"] == 0
    n = conn.execute("SELECT COUNT(*) FROM groups WHERE method = 'similar' AND wasted > 0").fetchone()[0]
    assert totals.read(conn, "method_counts").value["similar"][0] == n


def _scanner_form(conn, **over) -> dict:
    """The Setup form as it stands, with ``over`` changed."""
    s = db.get_settings(conn)
    sc = s["scanners"]
    form = {f"scan_{k}": "1" if sc.get(k) else "" for k in ("photo", "video", "audio", "archive")}
    form.update({k: "1" if s[k] else "" for k in ("image_matching", "metadata", "similar_matching", "similar_media")})
    form.update({"similar_threshold": str(s["similar_threshold"]), "min_size": str(s["min_size"]),
                 "archive_scope": ("every" if s["archives_everywhere"] else "takeout") if sc.get("archive") else "off"})
    form.update(over)
    return form


def test_turning_a_method_off_drops_only_its_groups(unraid, conn, photos):  # noqa: F811
    _run(unraid, "scan")
    assert conn.execute("SELECT 1 FROM groups WHERE method = 'similar'").fetchone()
    exact = conn.execute("SELECT id FROM groups WHERE method = 'exact' ORDER BY id").fetchall()
    with make_client(unraid) as client:
        client.post("/setup/settings", data=_scanner_form(conn, similar_matching=""))
    job = conn.execute("SELECT id, params FROM jobs WHERE type = 'regroup' ORDER BY id DESC").fetchone()
    assert job is not None and '"drop"' in job["params"] and "similar" in job["params"]
    import json
    _run(unraid, "regroup", json.loads(job["params"]))
    assert not conn.execute("SELECT 1 FROM groups WHERE method = 'similar'").fetchone()
    assert conn.execute("SELECT id FROM groups WHERE method = 'exact' ORDER BY id").fetchall() == exact
    assert totals.read(conn, "method_counts").value["similar"] == [0, 0]


def test_turning_a_method_on_queues_nothing(unraid, conn, photos):  # noqa: F811
    _run(unraid, "scan")
    db.set_settings(conn, {"similar_matching": False})
    with make_client(unraid) as client:
        client.post("/setup/settings", data=_scanner_form(conn, similar_matching="1"))
    assert not conn.execute("SELECT 1 FROM jobs WHERE type = 'regroup'").fetchone()
