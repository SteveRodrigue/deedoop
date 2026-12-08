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
