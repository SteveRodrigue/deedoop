"""Every tab answers at once on a big index: heavy counts come from summaries.py
(found live: on ~2M files Checks took 10 s, Changes 8 s, Archives 5 s, the
Dashboard 3 s, and longer from an array disk while a scan wrote)."""

import re
import threading
import time

from deedoop import db, media_similar, queries, similar, summaries
from tests.test_web import make_client


def _root(c, disk="disk1", share="Photos") -> int:
    return c.execute("INSERT INTO roots(path, disk, share, user_path, created_at) VALUES (?, ?, ?, ?, 0)",
                     (f"/mnt/{disk}/{share}", disk, share, f"/mnt/user/{share}")).lastrowid


def _file(c, root, name, d="2014", ext="jpg", size=1000) -> int:
    return c.execute("INSERT INTO files(root_id, dir, name, size, mtime_ns, dev, inode, nlink, ext, last_seen_run) "
                     "VALUES (?, ?, ?, ?, 0, 1, abs(random()), 1, ?, 1)", (root, d, name, size, ext)).lastrowid


# -- the cache ------------------------------------------------------------------------


def test_outdated_result_shows_at_once_while_the_new_one_is_worked_out(unraid, conn):
    s = summaries.Summaries(unraid.db_path, wait=0)
    gate, calls = threading.Event(), []

    def slow(c):
        calls.append(1)
        gate.wait(5)
        return {"n": len(calls)}

    first = s.get(conn, "k", slow)
    assert not first.ready and not first.fresh  # nothing yet: the page shows a placeholder
    for _ in range(100):
        if calls:
            break
        time.sleep(0.01)
    assert s.get(conn, "k", slow).value is None
    time.sleep(0.05)
    assert len(calls) == 1  # one count at a time per key
    gate.set()
    for _ in range(100):
        if s.get(conn, "k", slow).fresh:
            break
        time.sleep(0.02)
    snap = s.get(conn, "k", slow)
    assert snap.fresh and snap.value == {"n": 1}
    gate.clear()
    s.changed()  # a POST from the web UI
    stale = s.get(conn, "k", slow)
    assert not stale.fresh and stale.value == {"n": 1} and stale.at is not None  # the old numbers, marked updating
    gate.set()


def test_a_job_outdates_results_and_a_running_one_refreshes_them_at_most_every_few_minutes(unraid, conn):
    s = summaries.Summaries(unraid.db_path, wait=5, running_every=3600)
    assert s.get(conn, "k", lambda c: 1).fresh
    jid = db.enqueue_job(conn, "scan")
    assert s.get(conn, "k", lambda c: 2).value == 2
    conn.execute("UPDATE jobs SET state = 'running' WHERE id = ?", (jid,))
    assert s.get(conn, "k", lambda c: 3).value == 3
    assert s.get(conn, "k", lambda c: 4).fresh  # the scan's writes do not outdate it every time
    conn.execute("UPDATE jobs SET state = 'done', finished_at = 1 WHERE id = ?", (jid,))
    assert s.get(conn, "k", lambda c: 5).value == 5


def test_a_failed_count_stops_asking_until_something_changes(unraid, conn):
    s = summaries.Summaries(unraid.db_path, wait=5)

    def broken(c):
        raise RuntimeError("boom")

    assert s.get(conn, "k", broken).failed
    assert s.get(conn, "k", broken).failed  # no endless retries (or page refreshes)
    s.changed()
    assert s.get(conn, "k", lambda c: 7).value == 7


def test_page_views_never_write_but_a_finished_job_saves_results_for_a_restart(unraid, conn):
    """SC1: a GET never changes the index. The worker saves the summaries after a
    job, so after a restart pages show the last numbers at once, as updating."""
    s = summaries.Summaries(unraid.db_path, wait=5)
    s.register("total", lambda c: {"files": 42})
    assert s.get(conn, "total", lambda c: {"files": 42}).fresh
    assert conn.execute("SELECT COUNT(*) FROM summaries").fetchone()[0] == 0
    s.job_finished()
    for _ in range(100):
        if conn.execute("SELECT COUNT(*) FROM summaries").fetchone()[0]:
            break
        time.sleep(0.02)
    restarted = summaries.Summaries(unraid.db_path, wait=0)
    snap = restarted.get(conn, "total", lambda c: time.sleep(1) or {"files": 43})
    assert snap.value == {"files": 42} and not snap.fresh  # the saved numbers, refreshed in the background


# -- the pages --------------------------------------------------------------------------


def test_a_slow_check_shows_a_placeholder_then_fills_in_with_htmx(unraid, monkeypatch):
    gate = threading.Event()
    real = queries.same_path_on_two_disks

    def slow(c, limit=500):
        gate.wait(10)
        return real(c, limit)

    monkeypatch.setattr(queries, "same_path_on_two_disks", slow)
    c = db.connect(unraid.db_path)
    r1, r2 = _root(c, "disk1"), _root(c, "disk2")
    _file(c, r1, "IMG_1.jpg")
    _file(c, r2, "IMG_1.jpg")
    c.close()
    with make_client(unraid) as client:
        client.app.state.summaries.wait = 0
        t0 = time.perf_counter()
        r = client.get("/same-path")
        assert time.perf_counter() - t0 < 2
        assert "Looking through the index" in r.text and "IMG_1.jpg" not in r.text
        poll = re.search(r'<p id="counts-status"[^>]*>', r.text).group(0)
        assert 'hx-get="/same-path"' in poll and 'hx-select-oob="#checks-same,#checks-errors"' in poll
        assert 'id="checks-same"' in r.text and 'id="checks-errors"' in r.text
        gate.set()
        for _ in range(200):
            r = client.get("/same-path")
            if "IMG_1.jpg" in r.text:
                break
            time.sleep(0.02)
        assert "IMG_1.jpg" in r.text and "disk1, disk2" in r.text
        assert '<p id="counts-status" hidden></p>' in r.text  # fresh: htmx stops asking


def test_every_tab_answers_while_its_counts_are_worked_out(unraid, monkeypatch):
    """With every heavy count stuck, each tab still answers, with placeholders."""
    gate = threading.Event()
    for mod, name in ((queries, "index_stats"), (queries, "wasted_by_category"), (queries, "per_disk"),
                      (queries, "root_counts"), (queries, "same_path_on_two_disks"), (similar, "counts"),
                      (media_similar, "counts")):
        real = getattr(mod, name)
        monkeypatch.setattr(mod, name, lambda *a, _real=real, **k: gate.wait(10) and _real(*a, **k))
    c = db.connect(unraid.db_path)
    _file(c, _root(c), "a.jpg")
    c.close()
    try:
        with make_client(unraid) as client:
            client.app.state.summaries.wait = 0
            for path in ("/", "/duplicates", "/review", "/review?kind=media", "/same-path", "/setup", "/changes",
                         "/archives", "/plans", "/reorganize", "/login"):
                t0 = time.perf_counter()
                r = client.get(path)
                assert r.status_code == 200, path
                assert time.perf_counter() - t0 < 2, path
            assert "Working out the numbers for this page for the first time" in client.get("/").text
            assert client.get("/api/status").json()["fresh"] is False
    finally:
        gate.set()


def test_after_a_change_the_page_never_shows_the_old_numbers_as_current(unraid):
    c = db.connect(unraid.db_path)
    r = _root(c)
    a, b = _file(c, r, "a.jpg"), _file(c, r, "b.jpg")
    g = c.execute("INSERT INTO groups(method, key, size, file_count, copies, wasted, category, built_at) "
                  "VALUES ('exact', 'k', 1000, 2, 2, 1000, 'photo', 0)").lastrowid
    c.executemany("INSERT INTO group_members(group_id, file_id) VALUES (?, ?)", [(g, a), (g, b)])
    c.close()
    with make_client(unraid) as client:
        assert "marked for removal" not in client.get("/duplicates").text
        client.post("/marks/group", data={"group_id": g, "keep": a})
        assert "marked for removal" in client.get("/duplicates").text
        assert "Remove 1 copy" in client.get("/changes").text


# -- the queries -------------------------------------------------------------------------


def test_review_queue_is_undecided_first_then_later_each_closest_first(unraid, conn):
    r = _root(conn)
    f = [_file(conn, r, f"p{i}.jpg") for i in range(6)]
    for i in f:
        conn.execute("INSERT INTO hashes(file_id, kind, value) VALUES (?, 'img_exact', ?)", (i, bytes([i % 256]) * 8))
    conn.executemany("INSERT INTO similar_pairs(a, b, pdist, ddist) VALUES (?, ?, ?, ?)",
                     [(f[0], f[1], 1, 1), (f[2], f[3], 3, 0), (f[4], f[5], 2, 9)])
    assert similar.decide(conn, f[0], f[1], "later")
    order = [(p["a"], p["b"]) for p in similar.queue(conn, 10, limit=3)]
    assert order == [(f[4], f[5]), (f[2], f[3]), (f[0], f[1])]
    assert [(p["a"], p["b"]) for p in similar.queue(conn, 10, limit=1)] == [(f[4], f[5])]
    plan = " ".join(row[3] for row in conn.execute(
        "EXPLAIN QUERY PLAN " + similar.PAIRS_WITH_DECISION + " AND rv.decision IS NULL "
        "ORDER BY sp.pdist, sp.ddist, sp.a, sp.b LIMIT 2", {"t": 10}))
    assert "similar_pairs_dist" in plan and "TEMP B-TREE" not in plan  # read in order, stops early


def test_media_review_queue_is_undecided_first_then_later_best_first(unraid, conn):
    r = _root(conn, share="Music")
    f = [_file(conn, r, f"s{i}.mp3", ext="mp3") for i in range(6)]
    for i in f:
        conn.execute("INSERT INTO hashes(file_id, kind, value) VALUES (?, 'mkey', ?)", (i, bytes([i % 256]) * 8))
    conn.executemany("INSERT INTO media_pairs(a, b, kind, score) VALUES (?, ?, 'audio', ?)",
                     [(f[0], f[1], 0.99), (f[2], f[3], 0.9), (f[4], f[5], 0.95)])
    assert media_similar.decide(conn, f[0], f[1], "later")
    order = [(p["a"], p["b"]) for p in media_similar.queue(conn, limit=3)]
    assert order == [(f[4], f[5]), (f[2], f[3]), (f[0], f[1])]


def test_archive_list_starts_from_the_archives_not_every_file(unraid, conn):
    r = _root(conn, share="Backups")
    for i in range(20):
        _file(conn, r, f"n{i}.jpg")
    z = _file(conn, r, "takeout.zip", ext="zip")
    conn.execute("INSERT INTO archives(file_id, kind, indexed_at) VALUES (?, 'zip', 0)", (z,))
    sqls = []
    conn.set_trace_callback(sqls.append)
    assert [a["label"] for a in queries.archive_list(conn)] == ["takeout.zip"]
    conn.set_trace_callback(None)
    sql = next(s for s in sqls if "FROM archives a" in s)
    plan = " ".join(row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + sql))
    assert plan.startswith("SCAN a") and "files_size" not in plan, plan


def test_rebuilt_groups_are_counted_again_while_the_scan_still_runs(unraid, conn):
    # Steve's scan built its groups, then spent a long time on similar photos
    # while the dashboard still showed 0 copies from before.
    rev = [None]
    s = summaries.Summaries(unraid.db_path, wait=5, running_every=3600, running_rev=lambda: rev[0])
    jid = db.enqueue_job(conn, "scan")
    conn.execute("UPDATE jobs SET state = 'running' WHERE id = ?", (jid,))
    assert s.get(conn, "k", lambda c: 0).value == 0
    assert s.get(conn, "k", lambda c: 1).value == 0  # still fresh
    rev[0] = 1234.5  # the groups were rebuilt
    assert s.get(conn, "k", lambda c: 7).value == 7


def test_a_finished_count_stays_fresh_while_the_scan_runs_even_when_its_duration_changes(unraid, conn):
    # Found live (scan #11, archive phase): the "fresh for a while" window was
    # worked out from the last count's duration, so a count that took longer or
    # shorter than the one before was outdated the moment it finished; the
    # counts went round for hours and the page said "Numbers from 18:06" at 20:26.
    s = summaries.Summaries(unraid.db_path, wait=5, running_every=0.3)
    jid = db.enqueue_job(conn, "scan")
    conn.execute("UPDATE jobs SET state = 'running' WHERE id = ?", (jid,))
    calls = []

    def count(c):
        calls.append(1)
        time.sleep(0.05 * len(calls))  # each count takes a different time
        return len(calls)

    assert s.get(conn, "k", count).value == 1
    for _ in range(4):
        snap = s.get(conn, "k", count)
        assert snap.fresh and snap.value == 1  # not counted again straight away
    time.sleep(0.35)
    assert s.get(conn, "k", count).value == 2  # after the window: counted again


def test_a_slow_count_stays_fresh_four_times_as_long_as_it_took(unraid, conn):
    s = summaries.Summaries(unraid.db_path, wait=5, running_every=0.05)
    jid = db.enqueue_job(conn, "scan")
    conn.execute("UPDATE jobs SET state = 'running' WHERE id = ?", (jid,))
    calls = []

    def slow(c):
        calls.append(1)
        time.sleep(0.15)
        return len(calls)

    assert s.get(conn, "k", slow).value == 1
    time.sleep(0.2)
    assert s.get(conn, "k", slow).fresh  # 0.2 s < 4 x 0.15 s
    time.sleep(0.5)
    assert not s.get(conn, "k", slow, wait=0).fresh


def test_the_updating_line_says_when_the_count_now_running_started(unraid, conn):
    s = summaries.Summaries(unraid.db_path, wait=0)
    first = threading.Event()
    gate = threading.Event()
    assert s.get(conn, "k", lambda c: 1, wait=5).fresh
    s.changed()

    def slow(c):
        first.set()
        gate.wait(5)
        return 2

    s.get(conn, "k", slow)
    assert first.wait(5)
    snap = s.get(conn, "k", slow)
    assert not snap.fresh and snap.started is not None and snap.value == 1
    v = summaries.view([snap], ["x"])
    assert v["updating"] and v["since"] == snap.at and v["started"] == snap.started and not v["waiting"]
    gate.set()


def test_the_updating_line_says_how_old_the_numbers_are_when_new_ones_come_and_that_nothing_needs_doing():
    """Found live: "Updating in the background. Numbers below are from 22:53:28."
    for hours read as stuck and gave nothing to act on."""
    import jinja2

    from deedoop.control import fmt_seconds
    from deedoop.web.app import HERE

    env = jinja2.Environment(loader=jinja2.FileSystemLoader(HERE / "templates"), autoescape=True)
    env.filters["clock"] = lambda ts: time.strftime("%H:%M:%S", time.localtime(ts))
    env.filters["seconds"] = fmt_seconds

    class Req:
        class url:
            path, query = "/", ""

    def render(snap, running=False):
        return " ".join(env.get_template("_counts_status.html").render(
            heavy=summaries.view([snap], ["x"]), request=Req, jobbar={"running": running}).split())

    def clock(ts):
        return time.strftime("%H:%M:%S", time.localtime(ts))

    now = time.time()
    # A count that took 25 min last time started 15 min ago: ready in about 10 min.
    text = render(summaries.Snap("k", 1, now - 8 * 3600, False, took=1500, started=now - 900), running=True)
    assert "The numbers on this page are from <b>" + clock(now - 8 * 3600) + "</b> (8 h 00 min ago)." in text
    assert "being worked out since " + clock(now - 900) in text
    assert "should be ready around <b>" + clock(now + 600) + "</b> (the last count took 25 min)" in text
    assert "nothing to do" in text and "Updating in the background" not in text
    # Past the time it took last time: say so, and why when a scan runs.
    text = render(summaries.Snap("k", 1, now - 3600, False, took=600, started=now - 900), running=True)
    assert "takes longer than last time (10 min) because the scan keeps the disks busy" in text
    assert "ready around" not in text
    # Waiting for the one slot.
    text = render(summaries.Snap("k", 1, now - 30, False, took=5))
    assert "next in line, after another page's count." in text and "ago" not in text
    # A quick count running now: no time estimate.
    text = render(summaries.Snap("k", 1, now - 300, False, took=2, started=now - 1))
    assert "Newer ones are being worked out now." in text and "(5 min ago)" in text
