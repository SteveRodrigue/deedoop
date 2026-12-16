import json
import os
import time
from pathlib import Path

import pytest

from deedoop import db, totals, writable
from deedoop.config import AppConfig
from deedoop.control import Control, Status
from deedoop.engine import ScanContext, run_scan


def write(p: Path, data: bytes, mtime: float | None = None) -> Path:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)
    if mtime is not None:
        os.utime(p, (mtime, mtime))
    return p


@pytest.fixture(autouse=True)
def _counts_wait_for_results(monkeypatch):
    """Pages wait for their counts (summaries.py) a little longer than in the app,
    so a slow test machine never sees a placeholder where a test expects a number.
    tests/test_summaries.py turns the wait off to see the placeholders."""
    from deedoop import summaries

    monkeypatch.setattr(summaries, "WAIT", 10.0)


@pytest.fixture(autouse=True)
def _calm_server(monkeypatch):
    """Index work waits while the whole server is strained (indexpace.py). The
    test machine's own load is not a user's server: tests see a calm one, and
    tests/test_indexpace.py sets the strain it needs."""
    from deedoop import pace

    monkeypatch.setattr(pace, "host_strain", lambda proc="/proc": {})


@pytest.fixture(autouse=True)
def _fresh_folder_checks():
    """The Changes page keeps its folder checks a few minutes; each test's
    folders are new."""
    from deedoop import changes

    changes._PREVIEW_PERMS.clear()


@pytest.fixture
def unraid(tmp_path):
    """A fake Unraid /mnt: disk1, disk2, a cache pool and /mnt/user."""
    mnt = tmp_path / "mnt"
    for d in ("disk1/Photos", "disk2/Photos", "cache/Docs", "disk2/Docs", "disk1/appdata",
              "user/Photos", "user/Docs", "user/appdata", "user0", "disks/usb/Backup"):
        (mnt / d).mkdir(parents=True)
    cfg = AppConfig(config_dir=tmp_path / "config", mnt=mnt)
    db.init(cfg.db_path)
    return cfg


@pytest.fixture
def conn(unraid):
    c = db.connect(unraid.db_path)
    yield c
    c.close()


def scan(cfg: AppConfig, job_id: int | None = None, control: Control | None = None) -> dict:
    c = db.connect(cfg.db_path)
    try:
        jid = job_id or db.enqueue_job(c, "scan")
    finally:
        c.close()
    result = run_scan(ScanContext(cfg.db_path, cfg.mnt, jid, control or Control(), Status()))
    # As the worker records it: the next scan with the same settings looks only
    # at what changed since (engine.last_scan_like).
    c = db.connect(cfg.db_path)
    try:
        c.execute("UPDATE jobs SET state = 'done', finished_at = ?, progress = ? WHERE id = ?",
                  (time.time(), json.dumps({"result": result}), jid))
        if not result.get("unchanged"):
            totals.refresh(c, "scan", jid)
    finally:
        c.close()
    return result


# -- signed-in web clients (milestone 6.5) ----------------------------------------

TEST_USER = "admin"
TEST_PASSWORD = "correct horse battery staple"


def ensure_admin(cfg: AppConfig) -> None:
    from deedoop import auth

    c = db.connect(cfg.db_path)
    try:
        if not auth.has_admin(c):
            auth.create_admin(c, TEST_USER, TEST_PASSWORD)
    finally:
        c.close()


def sign_in(client, cfg: AppConfig, password: str = TEST_PASSWORD) -> None:
    """Sign the TestClient in and send the session's CSRF token on every request."""
    r = client.post("/login", data={"username": TEST_USER, "password": password}, follow_redirects=False)
    assert r.status_code == 303 and "error" not in r.headers["location"], r.headers.get("location")
    c = db.connect(cfg.db_path)
    try:
        csrf = db.web(c).execute("SELECT csrf FROM sessions ORDER BY created_at DESC LIMIT 1").fetchone()[0]
    finally:
        c.close()
    client.headers["X-CSRF-Token"] = csrf


def mountinfo(m, *rows):
    """A fake /proc/self/mountinfo: ``rows`` are (path under m, "rw"/"ro", fstype)."""
    lines = [f"{i} 1 0:{i} / {m}/{p}".rstrip("/") + f" {mode},relatime - {fs} src {mode}"
             for i, (p, mode, fs) in enumerate(rows, 10)]
    return "\n".join(lines) + "\n"


@pytest.fixture
def mounts(monkeypatch):
    """Set the mount table the app sees; cleared after the test."""
    def use(text):
        monkeypatch.setattr(writable, "read_mountinfo", lambda: text)
        writable.forget()
    yield use
    writable.forget()
