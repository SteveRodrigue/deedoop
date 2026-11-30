"""After a restart a job waits for Resume, and an unclean stop is noticed (v0.15.0).

Found live: a reboot or an update never stopped a scan, because the worker put
the running job back in the queue at every start, and a crash went unnoticed.
"""

import json
import time

from deedoop import db, restarts
from deedoop.worker import Worker
from tests.test_web import make_client


def _job(conn, type_="scan", state="running", params=None, started=None):
    jid = db.enqueue_job(conn, type_, params)
    conn.execute("UPDATE jobs SET state = ?, started_at = ? WHERE id = ?",
                 (state, time.time() - 600 if started is None else started, jid))
    return jid


def _crashed(cfg):
    restarts.marker_path(cfg.config_dir).write_text(json.dumps({"started": time.time() - 3600}))


def _state(conn, jid):
    return conn.execute("SELECT state FROM jobs WHERE id = ?", (jid,)).fetchone()[0]


def _log(conn, jid):
    return [(r["level"], r["message"]) for r in db.job_log(conn, jid)]


def test_a_job_stopped_by_a_clean_restart_waits_for_resume(unraid, conn):
    jid = _job(conn, state="queued")  # what a clean shutdown records
    out = restarts.begin(conn, unraid.config_dir)
    assert out == {"crashed": False, "held": [jid], "resumed": [], "scheduled_today": False}
    assert _state(conn, jid) == "interrupted"
    assert db.active_job(conn) is None  # the worker does not take it
    [n] = restarts.open_notices(conn)
    assert n["kind"] == "restart" and n["can_resume"] and n["job_id"] == jid
    assert "restarted" in n["text"] and "Resume" in n["text"]
    assert any("Waits for Resume" in m for _, m in _log(conn, jid))
    assert Worker(unraid)._run_next() is False


def test_a_job_left_running_by_a_crash_is_noticed(unraid, conn):
    jid = _job(conn, state="running")
    _crashed(unraid)
    out = restarts.begin(conn, unraid.config_dir)
    assert out["crashed"] and out["held"] == [jid]
    [n] = restarts.open_notices(conn)
    assert n["kind"] == "crash" and n["level"] == "warn" and n["can_resume"]
    assert "without shutting down cleanly" in n["text"]
    assert ("warn", "deedoop stopped without shutting down cleanly during this job (a crash, a forced stop or a "
                    "power cut)") in _log(conn, jid)
    assert restarts.marker_path(unraid.config_dir).exists()  # this run's marker


def test_a_crash_with_no_job_running_is_noticed_too(unraid, conn):
    _crashed(unraid)
    restarts.begin(conn, unraid.config_dir)
    [n] = restarts.open_notices(conn)
    assert n["kind"] == "crash" and n["job_id"] is None and not n["can_resume"]
    assert "No job was running" in n["text"]


def test_a_clean_stop_removes_the_marker_so_the_next_start_is_quiet(unraid, conn):
    w = Worker(unraid)
    w.start()
    try:
        assert restarts.marker_path(unraid.config_dir).exists()
    finally:
        w.shutdown()
    assert not restarts.marker_path(unraid.config_dir).exists()
    assert restarts.begin(conn, unraid.config_dir)["crashed"] is False
    assert restarts.open_notices(conn) == []


def test_the_setup_option_lets_jobs_carry_on_and_still_reports_a_crash(unraid, conn):
    db.set_settings(conn, {"resume_after_restart": True})
    clean = _job(conn, state="queued")
    assert restarts.begin(conn, unraid.config_dir)["resumed"] == [clean]
    assert _state(conn, clean) == "queued" and restarts.open_notices(conn) == []
    conn.execute("UPDATE jobs SET state = 'running' WHERE id = ?", (clean,))  # then it crashes
    restarts.begin(conn, unraid.config_dir)  # the marker of the start above is still there
    assert _state(conn, clean) == "queued"
    [n] = restarts.open_notices(conn)
    assert n["kind"] == "crash" and not n["can_resume"] and "carried on by itself" in n["text"]


def test_housekeeping_always_carries_on(unraid, conn):
    jid = _job(conn, "regroup", state="running")
    assert restarts.begin(conn, unraid.config_dir)["resumed"] == [jid]
    assert _state(conn, jid) == "queued" and restarts.open_notices(conn) == []


def test_jobs_queued_but_never_started_are_left_alone(unraid, conn):
    jid = db.enqueue_job(conn, "scan")
    restarts.begin(conn, unraid.config_dir)
    assert _state(conn, jid) == "queued" and restarts.open_notices(conn) == []


def test_an_interrupted_scheduled_scan_is_not_started_again_the_same_day(unraid, conn):
    _job(conn, state="queued", params={"scheduled": True}, started=time.time())
    w = Worker(unraid)
    w.start()
    try:
        assert w._last_schedule_day is not None
    finally:
        w.shutdown()


def test_a_new_scan_replaces_an_interrupted_one(unraid, conn):
    old = _job(conn, state="queued")
    restarts.begin(conn, unraid.config_dir)
    new = db.enqueue_job(conn, "scan")
    restarts.supersede(conn, conn.execute("SELECT * FROM jobs WHERE id = ?", (new,)).fetchone())
    assert _state(conn, old) == "stopped"
    [n] = restarts.open_notices(conn)
    assert not n["can_resume"] and "replaced" in n["text"]


def test_dismissing_an_interrupted_change_closes_it(unraid, conn):
    conn.execute("INSERT INTO actions(id, kind, mode, label, state, created_at) VALUES (7, 'remove', 'quarantine', 'x', 'running', ?)",
                 (time.time(),))
    jid = _job(conn, "action", state="running", params={"action_id": 7})
    restarts.begin(conn, unraid.config_dir)
    [n] = restarts.open_notices(conn)
    restarts.dismiss(conn, n["id"])
    assert _state(conn, jid) == "stopped"
    assert conn.execute("SELECT state FROM actions WHERE id = 7").fetchone()[0] == "stopped"
    assert restarts.open_notices(conn) == []


def test_dashboard_resume_and_dismiss(unraid):
    with make_client(unraid) as client:
        c = db.connect(unraid.db_path)
        try:
            jid = _job(c, state="running")  # not 'queued': the app's worker would take it first
            restarts.end(unraid.config_dir)  # the app's own start left its marker: a clean stop
            restarts.begin(c, unraid.config_dir)
            [n] = restarts.open_notices(c)
        finally:
            c.close()
        r = client.get("/")
        assert f'action="/notice/{n["id"]}/resume"' in r.text and "was stopped by a restart" in r.text
        assert "waits for Resume above" in r.text
        r = client.get("/setup")  # the status bar on the other pages points to it
        assert f'href="/#notice-{n["id"]}"' in r.text and "Resume or dismiss" in r.text
        assert client.post(f"/notice/{n['id']}/resume", follow_redirects=False).status_code == 303
        c = db.connect(unraid.db_path)
        try:
            assert _state(c, jid) in ("queued", "running", "done", "failed")  # back in the worker's hands
            assert restarts.open_notices(c) == []
            assert ("info", "Resume pressed: back in the queue") in _log(c, jid)
        finally:
            c.close()


def test_signed_out_visitors_cannot_resume_or_dismiss(unraid):
    with make_client(unraid, signed_in=False) as client:
        c = db.connect(unraid.db_path)
        try:
            jid = _job(c, state="running")  # not 'queued': the app's worker would take it first
            restarts.begin(c, unraid.config_dir)
            [n] = restarts.open_notices(c)
        finally:
            c.close()
        for what in ("resume", "dismiss"):
            assert client.post(f"/notice/{n['id']}/{what}", follow_redirects=False).status_code in (303, 401, 403)
        c = db.connect(unraid.db_path)
        try:
            assert _state(c, jid) == "interrupted" and len(restarts.open_notices(c)) == 1
        finally:
            c.close()


def test_setup_saves_the_option(unraid):
    with make_client(unraid) as client:
        assert 'name="resume_after_restart"' in client.get("/setup").text
        client.post("/setup/settings", data={"resume_after_restart": "1"})
        c = db.connect(unraid.db_path)
        try:
            assert db.get_settings(c)["resume_after_restart"] is True
        finally:
            c.close()
