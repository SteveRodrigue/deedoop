"""The index kept in RAM with a saved copy in appdata (DEEDOOP_INDEX_RAM,
ramindex.py). Found on a 2M-file index on a slow array disk (2026-12-07):
every page answered in under 0.1 s with the index in memory, and took
seconds to minutes from the disk."""

import os
import sqlite3
import time
from dataclasses import replace
from pathlib import Path

import pytest

from deedoop import auth, db, ramindex
from deedoop.config import AppConfig, _ram_folder


@pytest.fixture
def ramcfg(tmp_path):
    cfg = AppConfig(config_dir=tmp_path / "config", mnt=tmp_path / "mnt", index_ram=tmp_path / "ram")
    cfg.config_dir.mkdir()
    yield cfg
    db.set_web_home(None)


def _rows(path) -> int:
    c = sqlite3.connect(str(path))
    try:
        return c.execute("SELECT COUNT(*) FROM benchmarks").fetchone()[0]
    finally:
        c.close()


def _add(cfg, n=1):
    c = db.connect(cfg.db_path)
    with db.Tx(c):
        c.executemany("INSERT INTO benchmarks(created_at, result) VALUES (?, 'x')", [(time.time(),)] * n)
    c.close()


def test_the_folder_is_never_appdata_or_under_mnt(tmp_path):
    cfg, mnt = tmp_path / "config", tmp_path / "mnt"
    assert _ram_folder("/ram", cfg, mnt) == Path("/ram")
    assert _ram_folder("", cfg, mnt) is None
    assert _ram_folder("ram", cfg, mnt) is None                   # relative
    assert _ram_folder(str(cfg), cfg, mnt) is None                 # that is the saved copy's place
    assert _ram_folder(str(mnt / "disk1/x"), cfg, mnt) is None     # SC2: nothing written under /mnt


def test_a_new_index_lives_in_ram_and_the_account_and_settings_in_appdata(ramcfg):
    assert ramindex.prepare(ramcfg).startswith("kept in RAM")
    db.init(ramcfg.db_path)
    c = db.connect(ramcfg.db_path)
    auth.create_admin(c, "steve", "a long enough password 1")
    db.set_settings(c, {"min_size": 999})
    c.close()
    assert ramcfg.db_path.parent == ramcfg.index_ram and ramcfg.db_path.exists()
    assert db.web_path(ramcfg.db_path).parent == ramcfg.config_dir
    assert (ramcfg.config_dir / "deedoop-web.db").exists()
    assert not (ramcfg.index_ram / "deedoop-web.db").exists()


def test_save_then_a_host_restart_loads_the_saved_copy(ramcfg):
    ramindex.prepare(ramcfg)
    db.init(ramcfg.db_path)
    _add(ramcfg, 5)
    saver = ramindex.Saver(ramcfg)
    write_wal = Path(str(ramcfg.saved_db_path) + "-wal")
    write_wal.write_bytes(b"left from a run on the disk")  # must never be read into the new copy
    assert saver.save("test")
    assert not write_wal.exists() and not Path(str(ramcfg.saved_db_path) + ".saving").exists()
    assert _rows(ramcfg.saved_db_path) == 5
    # the host restarts: RAM is empty
    for f in ramcfg.index_ram.iterdir():
        f.unlink()
    assert ramindex.prepare(ramcfg).startswith("copied from appdata")
    assert _rows(ramcfg.db_path) == 5


def test_a_container_restart_keeps_the_newer_copy_in_ram(ramcfg):
    ramindex.prepare(ramcfg)
    db.init(ramcfg.db_path)
    _add(ramcfg, 2)
    assert ramindex.Saver(ramcfg).save()
    time.sleep(0.05)
    _add(ramcfg, 3)  # indexed after the save, not saved yet
    os.utime(ramcfg.db_path)
    assert "newer" in ramindex.prepare(ramcfg)
    assert _rows(ramcfg.db_path) == 5


def test_a_failed_save_keeps_the_previous_copy(ramcfg, monkeypatch):
    ramindex.prepare(ramcfg)
    db.init(ramcfg.db_path)
    _add(ramcfg, 1)
    saver = ramindex.Saver(ramcfg)
    assert saver.save()
    _add(ramcfg, 1)

    def broken(path, *a, **k):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(db, "connect", broken)
    assert not saver.save()
    assert "disk I/O error" in saver.last_error
    assert _rows(ramcfg.saved_db_path) == 1
    assert not Path(str(ramcfg.saved_db_path) + ".saving").exists()


def test_every_job_ends_with_a_save(ramcfg):
    ramindex.prepare(ramcfg)
    db.init(ramcfg.db_path)
    saver = ramindex.Saver(ramcfg)
    saver.start()
    try:
        saver.job_started()
        _add(ramcfg, 4)
        time.sleep(0.05)
        saver.job_ended()
        for _ in range(100):
            if ramcfg.saved_db_path.exists() and _rows(ramcfg.saved_db_path) == 4:
                break
            time.sleep(0.05)
        assert _rows(ramcfg.saved_db_path) == 4
    finally:
        saver.stop(final=False)


def test_off_by_default_changes_nothing(tmp_path):
    cfg = AppConfig(config_dir=tmp_path, mnt=tmp_path / "mnt")
    assert cfg.db_path == cfg.saved_db_path == tmp_path / "deedoop.db"
    assert ramindex.prepare(cfg) == "off"
    assert db.WEB_HOME is None
    saver = ramindex.Saver(replace(cfg))
    assert not saver.enabled and not saver.save()


def test_the_dashboard_says_when_the_index_was_last_saved(unraid, tmp_path):
    from tests.test_web import make_client

    cfg = replace(unraid, index_ram=tmp_path / "ram")
    ramindex.prepare(cfg)  # what create_app does first; the test helper signs in before
    try:
        with make_client(cfg) as client:
            r = client.get("/")
            assert r.status_code == 200
            assert "Kept in RAM" in r.text, r.text[r.text.find("Index size"):][:600]
            client.app.state.worker.saver.save("test")
            assert "saved to appdata" in client.get("/").text
            assert "index is on an array disk" not in client.get("/").text
    finally:
        db.set_web_home(None)
