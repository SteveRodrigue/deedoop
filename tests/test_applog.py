"""Work outside a job says it is still at work, and the Log page's "deedoop
itself" entry shows it (applog.py, heartbeat.ticking). Compacting the index
or upgrading the database could run for an hour between two log lines."""

import logging
import time

from deedoop import applog, compact, db, heartbeat
from deedoop.compact import Compactor
from tests.test_compact import _drop_most, _fill
from tests.test_web import make_client


def test_a_long_step_ticks_on_a_backing_off_schedule_and_stops_with_it(caplog):
    caplog.set_level(logging.INFO, logger="deedoop.test")
    log = logging.getLogger("deedoop.test")
    with heartbeat.ticking(log, "Folding the write-ahead log", detail=lambda: "3.1 GB left",
                           ticks=(0.1, 0.25), every=0.3):
        time.sleep(0.8)
    lines = [r.getMessage() for r in caplog.records if r.name == "deedoop.test"]
    assert len(lines) == 3  # 0.1, 0.25 and 0.55 s
    assert lines[0] == "Folding the write-ahead log: still working (0 s so far, 3.1 GB left)"
    time.sleep(0.4)
    assert len([r for r in caplog.records if r.name == "deedoop.test"]) == 3  # over when the block ends


def test_a_short_step_says_nothing(caplog):
    caplog.set_level(logging.INFO, logger="deedoop.test")
    with heartbeat.ticking(logging.getLogger("deedoop.test"), "Database version 30"):
        pass
    assert not [r for r in caplog.records if r.name == "deedoop.test"]


def test_compacting_the_index_ticks_while_it_runs(unraid, monkeypatch):
    monkeypatch.setattr(compact, "MIN_FREE_BYTES", 1 << 20)
    _fill(unraid.db_path)
    _drop_most(unraid.db_path)
    seen = []
    real = heartbeat.ticking

    def ticking(log, what, detail=None, **kw):
        seen.append((log.name, what, detail()))
        return real(log, what, detail, **kw)

    monkeypatch.setattr(compact.heartbeat, "ticking", ticking)
    assert Compactor(unraid.db_path).run_once()["done"] == "convert"
    (name, what, detail) = seen[0]
    assert (name, what) == ("deedoop.compact", "Compacting the index") and detail.startswith("write-ahead log ")


def test_the_upgrade_ticks_on_a_long_migration(tmp_path, monkeypatch):
    path = tmp_path / "deedoop.db"
    db.init(path)
    c = db.connect(path)
    c.execute(f"PRAGMA user_version={len(db.MIGRATIONS) - 1}")  # the last step is to do again
    c.close()
    seen = []
    real = heartbeat.ticking
    monkeypatch.setattr(db.heartbeat, "ticking", lambda log, what, *a, **kw: seen.append(what) or real(log, what))
    monkeypatch.setattr(db, "MIGRATIONS", [*db.MIGRATIONS[:-1], "SELECT 1"])
    db.init(path)
    assert seen == [f"Database version {len(db.MIGRATIONS)}"]


def test_the_log_page_shows_what_deedoop_itself_did(unraid):
    applog.install()
    logging.getLogger("deedoop.compact").warning("Index compacted in 42 s: 9.10 GB -> 6.20 GB")
    logging.getLogger("deedoop.worker").error("job 9: its process ended unexpectedly (exit code -9)")
    with make_client(unraid) as client:
        page = client.get("/log?job=-1").text
        assert 'value="-1" selected' in page and "deedoop itself" in page
        assert "Index compacted in 42 s" in page and "exit code -9" in page
        warn = client.get("/log?job=-1&level=warn").text
        assert "exit code -9" in warn and "Index compacted" in warn
        assert "This job is running" not in page
        assert client.get("/log?job=-2").status_code == 422  # SC7: bounded


def test_the_ring_keeps_only_the_latest_lines():
    h = applog.RingHandler(keep=3)
    log = logging.getLogger("deedoop.compact.ringtest")
    log.addHandler(h)
    try:
        for i in range(5):
            log.warning("line %d", i)
    finally:
        log.removeHandler(h)
    assert [r["message"] for r in h.lines()] == ["line 2", "line 3", "line 4"]
