"""Progress lines and heartbeats in a job's log (heartbeat.py).

2026-12-06: a spinner and a silent log for a long time is not a good
experience: is deedoop stuck, is it slow, what is going on? A Dashboard
count ran 19 minutes with only a spinner, and a Change sat 4 h 47 min in
"Building duplicate groups" with no log line at all."""

import logging
import sqlite3
import threading
import time

import pytest

from deedoop import changes, control, db, heartbeat
from deedoop.control import Status
from deedoop.heartbeat import Watcher
from tests.test_change_regroup import _setup
from tests.test_web import make_client


class Clock:
    def __init__(self, t: float = 1_000_000.0):
        self.t = t

    def __call__(self) -> float:
        return self.t


@pytest.fixture
def clock(monkeypatch):
    c = Clock()
    monkeypatch.setattr(control.time, "time", c)  # the status's clocks too
    return c


def _disk_scan(st: Status, disks=("disk1",)) -> None:
    st.reset(job=7, type="scan", phase="starting")
    st.set(per_disk=True, plan=["hash_full", "group"])
    st.set(phase="hash_full")
    for d in disks:
        st.disk_phase(d, "hash_full", todo_files=100, todo_bytes=100_000_000, done_files=0, done_bytes=0)


def _run(w: Watcher, clock: Clock, seconds: int, step=None) -> None:
    for _ in range(seconds):
        clock.t += 1
        if step:
            step()
        w.tick()


def _lines(st: Status, level: str | None = None) -> list[str]:
    return [m for _, lv, m in st.recent_log(10_000) if level is None or lv == level]


def test_a_moving_disk_gets_a_progress_line_after_a_minute_then_every_five(clock):
    st = Status()
    _disk_scan(st)
    w = Watcher(st, "normal", clock=clock)

    def work():
        st.add("disk1", "done_files", 0)
        st.add("disk1", "done_bytes", 50_000)
        st.disk("disk1", current=f"/mnt/disk1/f{int(clock.t) // 5}")

    _run(w, clock, 59, work)
    assert _lines(st, "progress") == []  # a short step stays silent
    _run(w, clock, 2, work)
    (first,) = _lines(st, "progress")
    assert first.startswith("disk1: Full hashing ") and "% (0 of 100 files, " in first
    assert "left" in first and ", now /mnt/disk1/f" in first
    _run(w, clock, 290, work)
    assert len(_lines(st, "progress")) == 1
    _run(w, clock, 15, work)
    assert len(_lines(st, "progress")) == 2


def test_a_quiet_disk_gets_a_heartbeat_at_2_and_5_minutes_then_every_5(clock):
    """2026-12-13: the log said "15 min so far" and then nothing for
    10 minutes (the next heartbeat was due at 30), so the scan looked frozen."""
    st = Status()
    _disk_scan(st)
    w = Watcher(st, "normal", clock=clock)
    _run(w, clock, 119)
    assert _lines(st, "progress") == []
    _run(w, clock, 2)
    (beat,) = _lines(st, "progress")
    assert beat == "disk1: Full hashing likely duplicates: still working, no progress for 2 min"
    _run(w, clock, 180)  # 5 minutes
    assert len(_lines(st, "progress")) == 2
    _run(w, clock, 3600)  # then every 5 minutes, however long it stays quiet: 10, 15, ... 65 min
    assert len(_lines(st, "progress")) == 2 + 12
    assert _lines(st, "progress")[-1].endswith("no progress for 1 h 05 min")


@pytest.mark.parametrize("detail, every", [("quiet", 900), ("normal", 300), ("detailed", 60)])
def test_a_quiet_step_is_never_silent_longer_than_the_progress_rhythm(detail, every):
    c = heartbeat.CADENCES[detail]
    assert c.beat_every <= c.every == every


@pytest.mark.parametrize("set_up, says", [
    (lambda st, now: st.note(db={"waits": {"11": now - 240}, "queries": {}}),
     "waiting for the index write lock for 6 min"),
    (lambda st, now: st.note(db={"waits": {}, "queries": {"11": now - 480}}),
     "a database query has been running for 10 min"),
    (lambda st, now: st.disk("disk1", current="/mnt/disk1/Takeout-003.zip"),
     "still on /mnt/disk1/Takeout-003.zip (2 min on this file)"),
    (lambda st, now: st.aside("disk1"), "paused while another program reads this disk"),
])
def test_a_heartbeat_says_why_a_disk_is_quiet(clock, set_up, says):
    st = Status()
    _disk_scan(st)
    st.disk("disk1", thread="11")
    w = Watcher(st, "normal", clock=clock)
    clock.t += 1
    set_up(st, clock.t)
    for _ in range(121):
        clock.t += 1
        if "another program" in says:
            st.aside("disk1")  # the reader keeps waiting
        w.tick()
    (beat,) = _lines(st, "progress")
    assert says in beat, beat


def test_another_threads_lock_wait_is_not_blamed_on_this_disk(clock):
    st = Status()
    _disk_scan(st)
    st.disk("disk1", thread="11")
    st.note(db={"waits": {"99": clock.t}, "queries": {}})
    w = Watcher(st, "normal", clock=clock)
    _run(w, clock, 121)
    assert "write lock" not in _lines(st, "progress")[0]


def test_finding_files_is_reported_while_it_runs(clock):
    st = Status()
    _disk_scan(st)
    st.disk_finding("disk1", "hash_full", 1)
    w = Watcher(st, "normal", clock=clock)
    _run(w, clock, 121)
    (beat,) = _lines(st, "progress")
    assert beat.startswith("disk1: Full hashing likely duplicates: still looking through the index for the files to read")


def test_lines_are_capped_per_minute_whatever_the_number_of_disks(clock):
    st = Status()
    disks = [f"disk{i}" for i in range(60)]
    _disk_scan(st, disks)
    w = Watcher(st, "detailed", clock=clock)
    _run(w, clock, 61, lambda: [st.add(d, "done_files", 1) for d in disks])
    assert len(_lines(st, "progress")) <= heartbeat.RATE_PER_MINUTE


def test_a_step_far_slower_than_last_time_is_warned_about_once(clock):
    st = Status()
    _disk_scan(st)
    w = Watcher(st, "normal", last={"disk_times": {"disk1": {"hash_full": 200}}}, clock=clock)
    _run(w, clock, 599, lambda: st.add("disk1", "done_files", 0))
    assert _lines(st, "warn") == []
    _run(w, clock, 3)
    assert _lines(st, "warn") == ["disk1: Full hashing likely duplicates has run 10 min; the last time it took 3 min"]
    _run(w, clock, 600)
    assert len(_lines(st, "warn")) == 1


def test_a_long_stall_warns_once_and_asks_for_the_stack(clock):
    st = Status()
    _disk_scan(st)
    asked = []
    w = Watcher(st, "quiet", on_stall=lambda: asked.append(1), clock=clock)
    _run(w, clock, heartbeat.STALL_SECONDS + 5)
    warn = _lines(st, "warn")
    assert len(warn) == 1 and "no progress for 30 min" in warn[0] and "container log" in warn[0]
    assert asked == [1]
    _run(w, clock, heartbeat.STALL_SECONDS)
    assert asked == [1]


def test_a_paused_job_is_not_silent_and_gets_no_heartbeat(clock):
    st = Status()
    _disk_scan(st)
    st.paused(True)
    w = Watcher(st, "normal", clock=clock)
    _run(w, clock, 3600)
    assert _lines(st, "progress") == [] and _lines(st, "warn") == []


def test_a_whole_job_step_logs_its_time_and_its_progress(clock):
    st = Status()
    st.reset(job=8, type="action", phase="starting")
    st.set(phase="group")
    w = Watcher(st, "normal", last={"step_times": {heartbeat.step_key("group", "archives sharing content"): 3}},
                clock=clock)
    st.set(step="exact copies")
    _run(w, clock, 4)
    st.set(step="archives sharing content")
    st.set(done=0, todo=40, unit="parts")
    _run(w, clock, 70, lambda: st.set(done=min(39, int(clock.t) % 40)))
    lines = _lines(st)
    assert "Building duplicate groups › exact copies: 4 s" in lines
    (prog,) = _lines(st, "progress")
    assert prog.startswith("Building duplicate groups › archives sharing content ") and " of 40 parts)" in prog
    assert "files/s" not in prog
    _run(w, clock, 600)  # no more progress: a heartbeat, and slower than the 3 s of last time
    assert any("archives sharing content has run 10 min; the last time it took 3 s" in m for m in _lines(st, "warn"))


def test_change_regroup_reports_each_step(conn):
    ids = _setup(conn)
    heard = []
    changes._refresh_groups(conn, set(ids[:600]), say=lambda **kw: heard.append(kw))
    steps = [kw["step"] for kw in heard if "step" in kw]
    assert steps[0].startswith("looking up") and "exact copies" in steps
    assert "archives sharing content" in steps and steps[-1] == ""
    assert {"done": 0, "todo": 2, "unit": "parts"} in heard


def test_lines_reach_the_container_log_once(caplog):
    caplog.set_level(logging.INFO, logger="deedoop.job")
    job_side, web_side = Status(echo=True), Status(echo=True)
    job_side.reset(job=5, phase="starting")
    web_side.reset(job=5, phase="starting")
    job_side.log("progress", "disk1: Full hashing 4.0%")
    job_side.log("warn", "from Python logging", echo=False)
    web_side.mirror(job_side.raw(), job_side.log_since(0)[0])
    web_side.log("info", "Paused")
    got = [r.getMessage() for r in caplog.records if r.name == "deedoop.job"]
    assert got == ["#5 disk1: Full hashing 4.0%", "#5 Paused"]


def test_progress_lines_have_their_own_budget():
    st = Status()
    st.reset(job=1, phase="starting")
    for i in range(control.LOG_LIMIT + 50):
        st.log("progress", f"p{i}")
    st.log("info", "a phase line still fits")
    assert st.recent_log(1)[0][2] == "a phase line still fits"


# -- the database's part --------------------------------------------------------------


def test_a_long_wait_for_the_write_lock_shows_and_still_ends(unraid, monkeypatch):
    monkeypatch.setattr(db, "LOCK_SLICE_MS", 100)
    monkeypatch.setattr(db, "LOCK_WATCH_MS", 0)
    holder, waiter = db.connect(unraid.db_path), db.connect(unraid.db_path)
    waiter.execute("PRAGMA busy_timeout=5000")
    holder.execute("BEGIN IMMEDIATE")
    seen, done = [], threading.Event()

    def wait():
        with db.Tx(waiter):
            pass
        done.set()

    t = threading.Thread(target=wait)
    t.start()
    for _ in range(50):
        time.sleep(0.05)
        if waits := db.activity()["waits"]:
            seen.append(waits)
            break
    holder.execute("COMMIT")
    t.join(5)
    assert seen and done.is_set()
    assert db.activity()["waits"] == {}
    assert waiter.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
    # and a wait longer than the connection's patience still fails as before
    waiter.execute("PRAGMA busy_timeout=300")
    holder.execute("BEGIN IMMEDIATE")
    t0 = time.monotonic()
    with pytest.raises(sqlite3.OperationalError, match="locked"):
        db.begin_immediate(waiter)
    assert 0.25 < time.monotonic() - t0 < 3
    holder.execute("ROLLBACK")
    holder.close()
    waiter.close()


def test_a_running_query_shows(unraid):
    c = db.connect(unraid.db_path)
    c.execute("WITH RECURSIVE n(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM n WHERE x < 300000) "
              "SELECT SUM(x) FROM n").fetchone()
    assert str(threading.get_ident()) in db.activity()["queries"]
    c.close()


def test_the_index_keeps_a_jobs_first_and_latest_progress_lines(conn, monkeypatch):
    monkeypatch.setattr(db, "PROGRESS_KEEP_FIRST", 3)
    monkeypatch.setattr(db, "PROGRESS_KEEP_LAST", 5)
    jid = db.enqueue_job(conn, "scan")
    for i in range(20):
        db.add_log(conn, jid, [(i, "progress", f"p{i}"), (i, "info", f"i{i}")])
    rows = [(r["level"], r["message"]) for r in db.job_log(conn, jid)]
    assert [m for lv, m in rows if lv == "progress"] == ["p0", "p1", "p2", "p15", "p16", "p17", "p18", "p19"]
    assert len([1 for lv, _ in rows if lv == "info"]) == 20
    assert [r["message"] for r in db.job_log(conn, jid, level="steps")] == [f"i{i}" for i in range(20)]


def test_the_log_page_shows_a_long_jobs_start_and_its_latest_lines(conn, monkeypatch):
    monkeypatch.setattr(db, "LOG_HEAD", 2)
    jid = db.enqueue_job(conn, "scan")
    db.add_log(conn, jid, [(i, "info", f"i{i}") for i in range(10)])
    rows, skipped = db.job_log_view(conn, jid, "all", limit=5)
    assert [r["message"] for r in rows] == ["i0", "i1", "i7", "i8", "i9"] and skipped == 5


# -- Setup and the /log page -----------------------------------------------------------------


def test_setup_chooses_the_log_detail(unraid):
    with make_client(unraid) as client:
        assert 'name="log_detail" value="normal" checked' in client.get("/setup").text
        client.post("/setup/settings", data={"disk_mode": "single", "log_detail": "detailed"})
        assert 'name="log_detail" value="detailed" checked' in client.get("/setup").text
        client.post("/setup/settings", data={"disk_mode": "single"})  # an older form keeps it
        r = client.post("/setup/settings", data={"disk_mode": "single", "log_detail": "<x>"}, follow_redirects=True)
        assert "Unknown log detail" in r.text
    c = db.connect(unraid.db_path)
    assert db.get_settings(c)["log_detail"] == "detailed"
    c.close()


def test_log_page_filters_progress_lines(unraid):
    c = db.connect(unraid.db_path)
    jid = db.enqueue_job(c, "scan")
    c.execute("UPDATE jobs SET started_at = 1, state = 'done' WHERE id = ?", (jid,))
    db.add_log(c, jid, [(1, "info", "Walking folders"), (2, "progress", "disk1: Walking folders 12 files"),
                        (3, "warn", "x: cannot read")])
    c.close()
    with make_client(unraid) as client:
        r = client.get(f"/log?job={jid}")
        assert "disk1: Walking folders 12 files" in r.text and '<span class="muted">progress</span>' in r.text
        r = client.get(f"/log?job={jid}&level=steps")
        assert "Walking folders" in r.text and "12 files" not in r.text and "cannot read" in r.text
        r = client.get(f"/log?job={jid}&level=warn")
        assert "cannot read" in r.text and "Walking folders" not in r.text


def test_a_stall_puts_every_threads_stack_in_the_container_log(unraid, caplog):
    from deedoop.worker import Worker

    caplog.set_level(logging.WARNING, logger="deedoop.worker")
    Worker(unraid)._dump_stacks()
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "no progress for a long while" in text and "test_a_stall_puts_every_threads_stack" in text


def test_a_job_process_writes_its_stack_when_asked(tmp_path):
    import os
    import signal
    import subprocess
    import sys

    if not hasattr(signal, "SIGUSR1"):
        pytest.skip("no SIGUSR1 here")
    code = ("import faulthandler, signal, sys, time\n"
            "faulthandler.register(signal.SIGUSR1, file=sys.stderr, all_threads=True)\n"
            "print('ready', flush=True)\n"
            "def waiting_in_a_step():\n    time.sleep(5)\n"
            "waiting_in_a_step()\n")
    p = subprocess.Popen([sys.executable, "-I", "-c", code], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    assert p.stdout.readline().strip() == "ready"
    os.kill(p.pid, signal.SIGUSR1)
    time.sleep(0.5)
    p.kill()
    assert "waiting_in_a_step" in p.communicate()[1]


def test_a_folder_being_walked_is_called_a_folder(clock):
    """Job 32 (2026-12-17) said "1 h 40 min on this file" about a folder."""
    st = Status()
    st.reset(job=7, type="scan", phase="starting")
    st.set(per_disk=True, plan=["walk", "group"])
    st.set(phase="walk")
    st.disk_phase("disk4", "walk", todo_files=0, todo_bytes=0, done_files=0, done_bytes=0)
    st.disk("disk4", thread="11", current="/mnt/disk4/backup")
    w = Watcher(st, "normal", clock=clock)
    _run(w, clock, 121)
    (beat,) = _lines(st, "progress")
    assert "still in the folder /mnt/disk4/backup (2 min in it so far)" in beat, beat
    assert "this file" not in beat


def test_a_heartbeat_says_when_index_work_waits_to_stay_gentle(clock):
    """Job 32: "still looking through the index" for hours, while its index
    reads were stepping aside. The heartbeat now says why it is slow."""
    st = Status()
    _disk_scan(st)
    st.disk("disk1", thread="11")
    st.disk_finding("disk1", "hash_full", 1)
    st.note(db={"waits": {}, "queries": {}, "paced": {"11": {"waited": 280.0, "why": "aside"},
                                                      "99": {"waited": 300.0, "why": "strain"}}})
    w = Watcher(st, "normal", clock=clock)
    _run(w, clock, 121)
    (beat,) = _lines(st, "progress")
    assert "still looking through the index" in beat
    assert "its index reads waited 4 min of the last 5 min to stay gentle (another program" in beat, beat
