"""Jobs wait while Unraid runs a parity check, sync, rebuild or clear (parity.py)."""

import time

import pytest
from fastapi.testclient import TestClient

from deedoop import db, parity
from deedoop.control import Control
from deedoop.web.app import create_app
from deedoop.worker import Worker

from .conftest import ensure_admin, sign_in

IDLE = 'mdState="STARTED"\nmdResync="0"\nmdResyncPos="0"\nmdResyncSize="1953514552"\nmdResyncAction="check P"\n'
CHECK = ('mdState="STARTED"\ncsrf_token="0123456789ABCDEF"\nmdResync="1953514552"\nmdResyncPos="976757276"\n'
         'mdResyncSize="1953514552"\nmdResyncAction="check P Q"\nmdResyncDt="5"\n')
PAUSED = CHECK.replace('mdResync="1953514552"', 'mdResync="0"')


@pytest.fixture
def varini(tmp_path, monkeypatch):
    f = tmp_path / "emhttp" / "var.ini"
    f.parent.mkdir()
    monkeypatch.setenv("DEEDOOP_UNRAID_VAR", str(f))

    def put(text: str | None):
        if text is None:
            f.unlink(missing_ok=True)
        else:
            f.write_text(text)
    return put


# -- reading var.ini ------------------------------------------------------------------

def test_missing_file_means_cannot_tell(varini):
    assert parity.read().state == parity.MISSING
    assert not parity.read().running


def test_idle_array(varini):
    varini(IDLE)
    s = parity.read()
    assert s.state == parity.IDLE and s.op is None  # the stale "check P" action is ignored


def test_running_check_with_progress(varini):
    varini(CHECK)
    s = parity.read()
    assert s.state == parity.BUSY and s.running
    assert s.op.kind == "check" and s.op.label == "Parity check" and s.op.pct == 50.0


def test_check_paused_by_unraid_is_not_running(varini):
    varini(PAUSED)
    s = parity.read()
    assert s.state == parity.BUSY and s.op is not None and not s.running


@pytest.mark.parametrize("action,kind", [("check P", "check"), ("check P Q", "check"), ("check", "read-check"),
                                         ("recon P", "sync"), ("recon Q", "sync"), ("recon D5", "rebuild"),
                                         ("recon P D2", "sync"), ("clear", "clear"), ("", "other")])
def test_kinds(action, kind):
    assert parity.classify(action)[0] == kind


def test_only_the_resync_fields_are_kept():
    # SC8: var.ini also holds the Unraid web UI's CSRF token; it is dropped as the file is read.
    fields = parity.parse(CHECK)
    assert set(fields) <= set(parity.FIELDS)
    assert "0123456789ABCDEF" not in repr(fields)


def test_garbage_and_oversized_files_are_unreadable(varini):
    varini("\x00\x01 not an ini")
    assert parity.read().state == parity.UNREADABLE
    varini('mdResyncPos="1"\n' + "x" * (parity.MAX_BYTES + 10))
    assert parity.read().state == parity.UNREADABLE


def test_unreadable_path(varini, tmp_path, monkeypatch):
    monkeypatch.setenv("DEEDOOP_UNRAID_VAR", str(tmp_path))  # a folder, not a file
    assert parity.read().state == parity.UNREADABLE


# -- the worker -------------------------------------------------------------------------

def _worker(cfg):
    w = Worker(cfg)
    w.control = Control()
    return w


def test_queued_job_waits_during_a_check(unraid, conn, varini):
    varini(CHECK)
    w = _worker(unraid)
    w._check_parity()
    db.enqueue_job(conn, "regroup")
    assert w.holding
    assert w._run_next() is False
    assert conn.execute("SELECT state FROM jobs").fetchone()[0] == "queued"
    varini(IDLE)
    w._check_parity()
    assert not w.holding
    assert w._run_next() is True
    assert conn.execute("SELECT state FROM jobs").fetchone()[0] == "done"


def test_running_job_pauses_and_carries_on(unraid, varini):
    w = _worker(unraid)
    w.current_job = 1
    w.status.reset(job=1, type="scan")
    varini(IDLE)
    w._check_parity()
    assert not w.control.paused
    varini(CHECK)
    w._check_parity()
    assert w.control.paused and w.parity_view()["held"]
    assert w.status.snapshot()["paused_since"]
    varini(IDLE)
    w._check_parity()
    assert not w.control.paused and not w.parity_view()["held"]
    lines = [m for _, _, m in w.status.recent_log(8)]
    assert any("paused until it ends" in m for m in lines) and any("carrying on" in m for m in lines)


def test_unraid_pausing_its_check_lets_the_job_run(unraid, varini):
    w = _worker(unraid)
    w.current_job = 1
    w.status.reset(job=1, type="scan")
    varini(CHECK)
    w._check_parity()
    assert w.control.paused
    varini(PAUSED)
    w._check_parity()
    assert not w.control.paused


def test_users_own_pause_survives_the_end_of_a_check(unraid, varini):
    w = _worker(unraid)
    w.current_job = 1
    w.status.reset(job=1, type="scan")
    varini(CHECK)
    w._check_parity()
    w.pause()
    varini(IDLE)
    w._check_parity()
    assert w.control.paused


def test_run_anyway_lasts_until_the_operation_ends(unraid, varini):
    w = _worker(unraid)
    w.current_job = 1
    w.status.reset(job=1, type="scan")
    varini(CHECK)
    w._check_parity()
    w.resume()  # "Run anyway"
    assert not w.control.paused and not w.holding and w.parity_view()["overridden"]
    w._check_parity()
    assert not w.control.paused
    varini(IDLE)
    w._check_parity()
    varini(CHECK)  # the next check waits again
    w._check_parity()
    assert w.control.paused


def test_setting_off_never_waits(unraid, conn, varini):
    db.set_settings(conn, {"pause_for_parity": False})
    varini(CHECK)
    w = _worker(unraid)
    w._check_parity()
    assert not w.holding


def test_turning_the_setting_off_resumes_a_held_job(unraid, conn, varini):
    w = _worker(unraid)
    w.current_job = 1
    w.status.reset(job=1, type="scan")
    varini(CHECK)
    w._check_parity()
    assert w.control.paused
    db.set_settings(conn, {"pause_for_parity": False})
    w.wake()
    w._check_parity()
    assert not w.control.paused


def test_no_compaction_during_a_check(unraid, varini, monkeypatch):
    varini(CHECK)
    w = _worker(unraid)
    w._check_parity()
    started = []
    monkeypatch.setattr(w.compactor, "maybe_start", lambda: started.append(1))
    w._housekeeping()
    assert not started


def test_running_compaction_yields_when_parity_check_starts(unraid, varini, monkeypatch):
    varini(IDLE)
    w = _worker(unraid)
    w._check_parity()
    calls = []
    monkeypatch.setattr(w.compactor, "make_way", lambda: calls.append(1))
    monkeypatch.setattr(w.compactor, "running", lambda: True)

    varini(CHECK)
    w._check_parity()
    assert calls == [1]

    # If compaction is somehow still running while parity holds, it keeps yielding.
    w._check_parity()
    assert calls == [1, 1]

    # When not running during subsequent polls while holding, make_way is not spammed.
    monkeypatch.setattr(w.compactor, "running", lambda: False)
    w._check_parity()
    assert calls == [1, 1]


# -- the pages ----------------------------------------------------------------------------

@pytest.fixture
def client(unraid):
    ensure_admin(unraid)
    w = Worker(unraid)
    app = create_app(unraid, worker=w, start_worker=False)
    with TestClient(app) as cl:
        sign_in(cl, unraid)
        yield cl, w


def test_setup_says_when_the_status_is_not_mounted(client, varini):
    cl, w = client
    w._check_parity()
    html = cl.get("/setup").text
    assert 'id="parity"' in html and "parity-missing" in html and "/var/local/emhttp" in html


def test_setup_saves_the_option(client, unraid, varini):
    cl, w = client
    r = cl.post("/setup/settings", data={"schedule_start": "01:00", "schedule_end": "07:00"}, follow_redirects=False)
    assert r.status_code == 303
    c = db.connect(unraid.db_path)
    try:
        assert db.get_settings(c)["pause_for_parity"] is False
    finally:
        c.close()
    w._check_parity()
    assert not w.parity_view()["enabled"]


def test_dashboard_and_status_bar_show_the_wait(client, unraid, varini):
    cl, w = client
    varini(CHECK)
    w._check_parity()
    c = db.connect(unraid.db_path)
    try:
        db.enqueue_job(c, "scan")
    finally:
        c.close()
    html = cl.get("/").text
    assert "waiting for the parity check" in html and "Run anyway" in html and "50.0% done" in html
    bar = cl.get("/partials/jobbar").text
    assert "waiting" in bar and "parity check ends" in bar
    assert "0123456789ABCDEF" not in html + bar  # SC8


def test_idle_dashboard_warns_a_new_scan_would_wait(client, varini):
    cl, w = client
    varini(CHECK)
    w._check_parity()
    assert "parity-idle" in cl.get("/").text


def test_run_anyway_starts_a_waiting_job(client, unraid, varini):
    cl, w = client
    varini(CHECK)
    w._check_parity()
    c = db.connect(unraid.db_path)
    try:
        db.enqueue_job(c, "regroup")
    finally:
        c.close()
    assert w._run_next() is False
    cl.post("/scan/resume", follow_redirects=False)
    assert w._run_next() is True


def test_watcher_thread_polls(unraid, varini, monkeypatch):
    import deedoop.worker as wk
    monkeypatch.setattr(wk, "PARITY_POLL_SECONDS", 0.05)
    w = Worker(unraid)
    w.start()
    try:
        varini(CHECK)
        for _ in range(100):
            if w.array.running:
                break
            time.sleep(0.05)
        assert w.array.running
    finally:
        w.shutdown(2)


def test_dashboard_warns_while_the_status_is_missing(client, unraid, varini):
    cl, w = client
    w._check_parity()
    html = cl.get("/").text
    assert "parity-missing-dash" in html and "can't tell whether Unraid is running a parity check" in html
    assert "very slow" in html and "/var/local/emhttp" in html
    varini(IDLE)
    w._check_parity()
    assert "parity-missing-dash" not in cl.get("/").text


def test_unreadable_status_warns_too(client, varini, tmp_path, monkeypatch):
    cl, w = client
    monkeypatch.setenv("DEEDOOP_UNRAID_VAR", str(tmp_path))  # a folder: can't be read as the file
    w._check_parity()
    assert "can't read it" in cl.get("/").text


def test_turning_the_option_off_hides_the_warning(client, unraid, varini):
    cl, w = client
    c = db.connect(unraid.db_path)
    try:
        db.set_settings(c, {"pause_for_parity": False})
    finally:
        c.close()
    w.wake()
    w._check_parity()
    assert "parity-missing-dash" not in cl.get("/").text
    assert "parity-missing" not in cl.get("/setup").text


# -- the benchmark only runs during normal Unraid operation --------------------------------

def test_benchmark_refused_during_a_check(client, unraid, varini):
    cl, w = client
    varini(CHECK)
    w._check_parity()
    r = cl.post("/setup/benchmark", follow_redirects=False)
    assert "error=" in r.headers["location"] and "parity" in r.headers["location"]
    c = db.connect(unraid.db_path)
    try:
        assert c.execute("SELECT COUNT(*) FROM jobs WHERE type = 'benchmark'").fetchone()[0] == 0
    finally:
        c.close()
    html = cl.get("/setup").text
    assert 'id="bench-parity"' in html


def test_benchmark_refused_even_when_waiting_is_off(client, unraid, varini):
    cl, w = client
    c = db.connect(unraid.db_path)
    try:
        db.set_settings(c, {"pause_for_parity": False})
    finally:
        c.close()
    varini(CHECK)
    w.wake()
    w._check_parity()
    assert "error=" in cl.post("/setup/benchmark", follow_redirects=False).headers["location"]


def test_queued_benchmark_waits_even_with_run_anyway(unraid, conn, varini):
    varini(CHECK)
    w = _worker(unraid)
    w._check_parity()
    db.enqueue_job(conn, "benchmark")
    w.resume()  # Run anyway
    assert not w.holding
    assert w._run_next() is False


def test_running_benchmark_stops_when_a_check_starts(unraid, varini):
    w = _worker(unraid)
    w.current_job = 1
    w.status.reset(job=1, type="benchmark")
    varini(IDLE)
    w._check_parity()
    assert not w.control.stopping
    varini(CHECK)
    w._check_parity()
    assert w.control.stopping and "parity check" in w.control.stop_reason
    assert not w.parity_view()["held"]
    warn_lines = [(lvl, msg) for _, lvl, msg in w.status.recent_log(8) if "benchmark stopped" in msg]
    assert len(warn_lines) == 1
    assert warn_lines[0][0] == "warn" and warn_lines[0][0] in db.LOG_LEVELS["steps"]


def test_benchmark_allowed_when_unraid_paused_its_check(client, unraid, varini):
    cl, w = client
    varini(PAUSED)
    w._check_parity()
    assert "error=" not in cl.post("/setup/benchmark", follow_redirects=False).headers["location"]
