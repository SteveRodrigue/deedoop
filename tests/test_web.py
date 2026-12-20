import csv
import io
import json
import os
import time

from fastapi.testclient import TestClient

from deedoop import benchmark, db
from deedoop.benchmark import BenchConfig
from deedoop.config import AppConfig
from deedoop.web.app import create_app
from deedoop.worker import Worker, in_window
from tests.conftest import ensure_admin, sign_in, write


def wait_idle(client, timeout=20):
    deadline = time.time() + timeout
    while time.time() < deadline:
        s = client.get("/api/status").json()
        if s["active"] is None:
            return s
        time.sleep(0.1)
    raise AssertionError("job did not finish")


class SignedInClient(TestClient):
    """A TestClient that signs in as the admin when the ``with`` block starts."""

    def __init__(self, app, cfg, signed_in=True):
        super().__init__(app)
        self.cfg, self.signed_in = cfg, signed_in

    def __enter__(self):
        client = super().__enter__()
        if self.signed_in:
            sign_in(client, self.cfg)
        return client


def make_client(cfg, signed_in=True):
    ensure_admin(cfg)
    worker = Worker(cfg, BenchConfig(seconds_per_test=0.2, bytes_per_test=8 << 20, min_sample_file=1 << 20))
    return SignedInClient(create_app(cfg, worker=worker), cfg, signed_in)


def test_end_to_end_setup_scan_report_export(unraid):
    m = unraid.mnt
    data = os.urandom(250_000)
    write(m / "disk1/Photos/IMG_1.jpg", data)
    write(m / "disk2/Photos/old backup/IMG_1 (1).jpg", data)
    with make_client(unraid) as client:
        r = client.get("/setup")
        assert r.status_code == 200
        assert "Photos" in r.text and "disk1, disk2" in r.text

        r = client.post("/setup/shares", data={"share": ["Photos"]}, follow_redirects=True)
        assert r.status_code == 200 and "checked" in r.text

        client.post("/scan/start")
        wait_idle(client)

        r = client.get("/")
        assert "250.0 KB" in r.text  # reclaimable

        r = client.get("/duplicates")
        assert "IMG_1 (1).jpg" in r.text and "/user/Photos/IMG_1.jpg" in r.text

        r = client.get("/duplicates?category=video")
        assert "No groups match these filters" in r.text

        rows = list(csv.DictReader(io.StringIO(client.get("/export/duplicates.csv").text)))
        assert len(rows) == 2 and {r["disk"] for r in rows} == {"disk1", "disk2"}
        assert rows[0]["user_path"].startswith(str(m / "user/Photos"))

        doc = json.loads(client.get("/export/duplicates.json").text)
        assert len(doc["groups"]) == 1 and len(doc["groups"][0]["files"]) == 2

        assert client.get("/same-path").status_code == 200


def test_settings_and_custom_folder(unraid):
    with make_client(unraid) as client:
        r = client.post("/setup/settings", data={
            "exclusions": "*.tmp\n  \n@eaDir", "takeout_paths": "/mnt/user/Takeout", "min_size": "1024",
            "disk_mode": "parallel", "parallel_disks": "3", "hash_threads": "1",
            "schedule_enabled": "1", "schedule_start": "01:00", "schedule_end": "07:00"}, follow_redirects=True)
        assert r.status_code == 200
        c = db.connect(unraid.db_path)
        s = db.get_settings(c)
        assert s["exclusions"] == ["*.tmp", "@eaDir"] and s["disk_mode"] == "parallel" and s["min_size"] == 1024
        assert s["schedule_enabled"] is True and s["takeout_paths"] == ["/mnt/user/Takeout"]

        r = client.post("/setup/custom", data={"path": "/etc"}, follow_redirects=True)
        assert "must be inside" in r.text
        r = client.post("/setup/custom", data={"path": str(unraid.mnt / "disks/usb/Backup")}, follow_redirects=True)
        assert "disks/usb/Backup" in r.text
        rid = c.execute("SELECT id FROM roots").fetchone()[0]
        client.post(f"/setup/root/{rid}/remove")
        assert c.execute("SELECT COUNT(*) FROM roots").fetchone()[0] == 0
        c.close()


def test_benchmark_job_and_apply(unraid):
    m = unraid.mnt
    for d in ("disk1/Photos", "disk2/Photos"):
        write(m / d / "big.bin", os.urandom(2 << 20))
    with make_client(unraid) as client:
        client.post("/setup/shares", data={"share": ["Photos"]})
        client.post("/setup/benchmark")
        wait_idle(client)
        r = client.get("/setup")
        assert "Proposal" in r.text and "disk1" in r.text
        client.post("/setup/benchmark/apply")
        c = db.connect(unraid.db_path)
        bench = json.loads(c.execute("SELECT result FROM benchmarks").fetchone()[0])
        assert {s["disk"] for s in bench["solo"]} == {"disk1", "disk2"}
        assert len(bench["combos"]) == 1
        # Apply takes the proposal as the scan pace reads it (a gentle scan may fit fewer disks than measured)
        settings = db.get_settings(c)
        assert settings["disk_mode"] == benchmark.for_pace(bench["proposal"], settings)["disk_mode"]
        c.close()


def test_old_password_variable_becomes_the_admin_password(tmp_path):
    (tmp_path / "mnt/user").mkdir(parents=True)
    cfg = AppConfig(config_dir=tmp_path / "cfg", mnt=tmp_path / "mnt", admin_password="an old long s3cret",
                    legacy_password_set=True)
    with TestClient(create_app(cfg, start_worker=False)) as client:
        assert client.get("/healthz").status_code == 200
        r = client.post("/login", data={"username": "admin", "password": "an old long s3cret"})
        assert r.status_code == 200 and "DEEDOOP_PASSWORD" in r.text  # signed in; asked to remove the variable


def test_schedule_window():
    import datetime as dt

    def at(h, m=0):
        return dt.datetime(2026, 1, 1, h, m)

    assert in_window(at(2), "01:00", "07:00")
    assert not in_window(at(8), "01:00", "07:00")
    assert in_window(at(23, 30), "22:00", "06:00") and in_window(at(3), "22:00", "06:00")
    assert not in_window(at(12), "22:00", "06:00")


def test_photos_file_page_and_thumbnails(unraid):
    from tests.test_images import jpeg, photo

    m = unraid.mnt
    im = photo(21)
    write(m / "disk1/Photos/2020/summer/a.jpg", jpeg(im, exif={0x010F: "Canon"}))
    write(m / "disk2/Photos/backup/a-edited.jpg", jpeg(im, exif={0x010F: "Nikon", 0x0110: "D750"}))
    write(m / "disk2/Photos/notes.txt", b"hello")
    with make_client(unraid) as client:
        client.post("/setup/shares", data={"share": ["Photos"]})
        client.post("/scan/start")
        wait_idle(client)

        r = client.get("/duplicates?method=image")
        assert "a-edited.jpg" in r.text and "differs" in r.text
        assert "Same photo, other metadata" in client.get("/").text

        r = client.get("/browse", follow_redirects=False)  # Browse is gone: Unraid's file manager lists folders
        assert r.status_code == 301 and r.headers["location"] == "/reorganize"
        assert ">Browse<" not in client.get("/").text

        c = db.connect(unraid.db_path)
        fid = c.execute("SELECT id FROM files WHERE name = 'a.jpg'").fetchone()[0]
        gid = c.execute("SELECT id FROM groups WHERE method = 'image'").fetchone()[0]
        txt = c.execute("SELECT id FROM files WHERE name = 'notes.txt'").fetchone()[0]
        c.close()
        r = client.get(f"/file/{fid}")
        assert "Image data (BLAKE3, metadata ignored)" in r.text and f"group={gid}" in r.text
        r = client.get(f"/duplicates?method=image&group={gid}")
        assert "Show all groups" in r.text

        r = client.get(f"/thumb/{fid}")
        assert r.status_code == 200 and r.headers["content-type"] == "image/jpeg" and r.content[:2] == b"\xff\xd8"
        assert list((unraid.config_dir / "thumbs").rglob("*.jpg"))  # cached in /config, never next to the photo
        assert client.get(f"/thumb/{txt}").status_code == 404
        assert client.get("/file/999999").status_code == 404


def test_theme_toggle_is_on_every_page(unraid):
    with make_client(unraid) as client:
        for path in ("/", "/duplicates", "/reorganize", "/setup", "/same-path"):
            r = client.get(path)
            assert 'data-theme-choice="dark"' in r.text and "deedoop-theme" in r.text, path
        css = client.get("/static/style.css").text
        assert ':root[data-theme="dark"]' in css and ':root:not([data-theme="light"])' in css


def test_saves_confirm_with_a_floating_toast(unraid):
    with make_client(unraid) as client:
        r = client.post("/setup/settings", data={"disk_mode": "single"}, follow_redirects=True)
        assert 'id="toasts" class="toasts" aria-live="polite"' in r.text
        assert 'data-toast="ok"' in r.text and "Settings saved" in r.text
        assert "<div class=\"flash ok\">Saved.</div>" not in r.text
        r = client.post("/setup/custom", data={"path": "/etc"}, follow_redirects=True)
        assert 'data-toast="err"' in r.text and "<strong>Error:</strong>" in r.text and "must be inside" in r.text
        # Unknown "saved" codes still confirm, without echoing the code.
        r = client.get("/setup?saved=whatever")
        assert "Saved" in r.text and "whatever" not in r.text
        # No toast without a save.
        assert "data-toast=" not in client.get("/setup").text
        # The page title holds only the title (the security log was once rendered into it).
        head = client.get("/setup").text.split("</title>")[0]
        assert head.endswith("<title>Setup · deedoop")


def test_other_saves_confirm_too(unraid):
    with make_client(unraid) as client:
        r = client.post("/review/threshold", data={"threshold": "6"}, follow_redirects=True)
        assert "Match closeness set to 6" in r.text and 'data-toast="ok"' in r.text
        r = client.post("/marks/clear", data={"everything": "1"}, follow_redirects=True)
        assert "All marks cleared" in r.text
        wait_idle(client)  # the recount the new closeness queued: a benchmark waits for no job to run
        r = client.post("/setup/benchmark", follow_redirects=True)
        assert "Benchmark started" in r.text
        wait_idle(client)


def test_read_only_mnt_is_flagged_when_changes_are_allowed(unraid, monkeypatch):
    from deedoop import changes
    with make_client(unraid) as client:
        c = db.connect(unraid.db_path)
        db.set_settings(c, {"allow_changes": True})
        c.close()
        assert 'id="mnt-readonly"' not in client.get("/").text
        monkeypatch.setattr(changes, "mnt_writable", lambda mnt: False)
        for url in ("/", "/setup", "/duplicates"):
            assert 'id="mnt-readonly"' in client.get(url).text, url
        r = client.get("/setup?saved=changes")
        assert "no writable folder yet" in r.text and 'data-toast="err"' in r.text
        # Benchmarks only read, so they still run on a read-only /mnt.
        r = client.post("/setup/benchmark", follow_redirects=True)
        assert "Benchmark started" in r.text
        wait_idle(client)
        c = db.connect(unraid.db_path)
        db.set_settings(c, {"allow_changes": False})
        c.close()
        assert 'id="mnt-readonly"' not in client.get("/").text


def test_first_run_form_says_where_the_setup_code_is(unraid):
    with TestClient(create_app(unraid, start_worker=False)) as client:
        page = client.get("/login").text
    step = page[page.index("Enter the setup code"):page.index("</form>")]
    assert "step 1 of 2" in step
    assert "<strong>Logs</strong>" in step
    assert "docker logs deedoop" in step
    assert 'name="password"' not in page
    assert page.index("Create the admin account</h2>") < page.index("<h2>Status</h2>")


def test_files_link_opens_unraids_file_manager(unraid, monkeypatch):
    """Browse is gone (0.43): the menu links to Unraid's own file manager instead."""
    with make_client(unraid) as client:
        page = client.get("/").text
        assert 'href="http://testserver/Shares/Browse?dir=/mnt/user" target="_blank" rel="noopener noreferrer"' in page


def test_unraid_url_setting_is_checked(monkeypatch):
    from deedoop.config import _web_url

    assert _web_url("https://tower.local:4443/") == "https://tower.local:4443"
    for bad in ("javascript:alert(1)", "https://u:p@tower", "http://tower/x", "ftp://tower", "http://tower:99999", ""):
        assert _web_url(bad) == "", bad


def test_scheduled_scan_stops_when_window_ends_but_manual_scan_continues(unraid, monkeypatch):
    import threading

    import deedoop.worker as wk

    monkeypatch.setattr(wk, "PARITY_POLL_SECONDS", 0.02)
    monkeypatch.setattr(wk, "WATCH_SECONDS", 0.02)
    c = db.connect(unraid.db_path)
    try:
        db.set_settings(c, {"schedule_enabled": True, "schedule_start": "01:00", "schedule_end": "07:00"})
        sched_id = db.enqueue_job(c, "scan", {"scheduled": True})
    finally:
        c.close()

    inside = [True]
    monkeypatch.setattr(wk, "in_window", lambda now, s, e: inside[0])
    started = threading.Event()
    release = threading.Event()

    def fake_run_scan(ctx):
        started.set()
        while not release.is_set():
            ctx.control.checkpoint()
            time.sleep(0.01)
        return {"groups": 0}

    monkeypatch.setattr(wk, "run_scan", fake_run_scan)
    w = Worker(unraid)
    w.start()
    try:
        assert started.wait(5)
        inside[0] = False  # schedule window closes while scheduled scan is running
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            c = db.connect(unraid.db_path)
            row = c.execute("SELECT state, error FROM jobs WHERE id = ?", (sched_id,)).fetchone()
            c.close()
            if row["state"] != "running":
                break
            time.sleep(0.02)
        assert row["state"] == "stopped" and row["error"] == "schedule window ended"

        # A manual scan started outside the window must NOT be stopped by the schedule check.
        started.clear()
        release.clear()
        c = db.connect(unraid.db_path)
        try:
            manual_id = db.enqueue_job(c, "scan")
        finally:
            c.close()
        w.wake()
        assert started.wait(5)
        time.sleep(0.1)
        assert not w.control.stopping
        release.set()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            c = db.connect(unraid.db_path)
            row = c.execute("SELECT state FROM jobs WHERE id = ?", (manual_id,)).fetchone()
            c.close()
            if row["state"] == "done":
                break
            time.sleep(0.02)
        assert row["state"] == "done"
    finally:
        release.set()
        w.shutdown(2)


def test_scan_stop_preserves_queued_action_and_closes_cancelled_queued_action(unraid, monkeypatch):
    from deedoop import changes, parity

    ensure_admin(unraid)
    w = Worker(unraid)
    app = create_app(unraid, worker=w, start_worker=False)

    c = db.connect(unraid.db_path)
    try:
        # 1) A running scan + a queued user action behind it: /scan/stop must NOT drop the queued action.
        scan_id = db.enqueue_job(c, "scan")
        c.execute("UPDATE jobs SET state = 'running', started_at = ? WHERE id = ?", (time.time(), scan_id))
        w.current_job = scan_id
        aid1 = changes._new_action(c, "remove", "quarantine", "Queued user change")
        act_job1 = changes._enqueue(c, aid1, "action")
        bench_id = db.enqueue_job(c, "benchmark")
    finally:
        c.close()

    with TestClient(app) as client:
        sign_in(client, unraid)
        r = client.post("/scan/stop", follow_redirects=False)
        assert r.status_code == 303
        assert w.control.stopping and w.control.stop_reason == "stopped by user"

        c = db.connect(unraid.db_path)
        try:
            assert c.execute("SELECT state FROM jobs WHERE id = ?", (bench_id,)).fetchone()[0] == "stopped"
            assert c.execute("SELECT state FROM jobs WHERE id = ?", (act_job1,)).fetchone()[0] == "queued"
            assert c.execute("SELECT state FROM actions WHERE id = ?", (aid1,)).fetchone()[0] == "queued"

            # 2) When the active job itself IS a queued action (e.g. held for parity), /scan/stop
            # cancels it AND closes the actions row as 'stopped' with finished_at (never stranded).
            w.current_job = None
            c.execute("UPDATE jobs SET state = 'stopped' WHERE id = ?", (scan_id,))
            w.array = parity.ArrayState(parity.BUSY, parity.Operation("check", "Parity check", True, 50.0))
        finally:
            c.close()

        r = client.post("/scan/stop", follow_redirects=False)
        assert r.status_code == 303
        c = db.connect(unraid.db_path)
        try:
            assert c.execute("SELECT state FROM jobs WHERE id = ?", (act_job1,)).fetchone()[0] == "stopped"
            a = c.execute("SELECT state, finished_at FROM actions WHERE id = ?", (aid1,)).fetchone()
            assert a["state"] == "stopped" and a["finished_at"] is not None
        finally:
            c.close()


def test_remove_non_empty_root_disables_and_queues_prune_root(unraid):
    """H6: removing a root with indexed files disables it immediately and
    enqueues a background prune_root job instead of cascading synchronously."""
    with make_client(unraid) as client:
        c = db.connect(unraid.db_path)
        try:
            rid = c.execute("INSERT INTO roots(path, disk, user_path, source, created_at) "
                            "VALUES ('/mnt/disks/usb/Data', 'disks/usb', '/mnt/disks/usb/Data', 'custom', 0)").lastrowid
            c.execute("INSERT INTO files(root_id, dir, name, size, mtime_ns, dev, inode, nlink, ext, last_seen_run) "
                      "VALUES (?, '', 'a.bin', 100, 0, 1, 1, 1, 'bin', 1)", (rid,))
        finally:
            c.close()

        r = client.post(f"/setup/root/{rid}/remove", follow_redirects=False)
        assert r.status_code == 303

        c = db.connect(unraid.db_path)
        try:
            root = c.execute("SELECT enabled FROM roots WHERE id = ?", (rid,)).fetchone()
            # Either still disabled (queued/running) or already pruned by worker
            assert root is None or root["enabled"] == 0
            assert c.execute("SELECT COUNT(*) FROM jobs WHERE type = 'prune_root'").fetchone()[0] == 1
        finally:
            c.close()

        wait_idle(client)
        c = db.connect(unraid.db_path)
        try:
            assert c.execute("SELECT COUNT(*) FROM roots WHERE id = ?", (rid,)).fetchone()[0] == 0
            assert c.execute("SELECT COUNT(*) FROM files WHERE root_id = ?", (rid,)).fetchone()[0] == 0
            assert c.execute("SELECT state FROM jobs WHERE type = 'prune_root'").fetchone()[0] == "done"
        finally:
            c.close()


def test_export_acquires_connection_inside_generator(unraid):
    """M5: export() acquires its pooled connection inside gen() so an
    un-iterated StreamingResponse never leaks a connection."""
    import asyncio

    ensure_admin(unraid)
    w = Worker(unraid)
    app = create_app(unraid, worker=w, start_worker=False)
    pool = app.state.pool
    gets = []
    real_get = pool.get

    def tracked_get():
        gets.append(1)
        return real_get()

    pool.get = tracked_get
    route = next(r for r in app.routes if getattr(r, "path", None) == "/export/duplicates.{fmt}")
    resp = route.endpoint("csv")
    assert gets == []  # not acquired before streaming starts

    async def drain():
        return [chunk async for chunk in resp.body_iterator]

    chunks = asyncio.run(drain())
    assert len(gets) == 1 and chunks
    assert len(pool._idle) == 1
    pool.close()
