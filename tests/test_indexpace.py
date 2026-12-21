"""Every heavy task on the index is gentle on the server (2026-12-16:
the 0.46.0 upgrade copied 7 GB of pairs at full speed and his whole server
stopped answering). Connections opened for work are paced, even inside one
long statement; only the web pages' own connections are not."""

import re
import time
from pathlib import Path

from deedoop import db, indexpace, pace

ROOT = Path(__file__).resolve().parents[1] / "deedoop"
host_strain = pace.host_strain  # the real one: conftest gives other tests a calm server


class FakeBudget(pace.Bucket):
    def __init__(self):
        super().__init__(1)
        self.spent = 0

    def spend(self, n, files=0, rate=None):
        self.spent += n


def _fake_io(monkeypatch, step=1_000_000):
    seen = [0]

    def io(tid):
        seen[0] += step
        return (seen[0], seen[0], 0, 0)
    monkeypatch.setattr(indexpace, "_io_so_far", io)
    monkeypatch.setattr(indexpace, "CHECK_SECONDS", 0)


def test_work_connections_are_paced_and_pages_are_not(unraid):
    c = db.connect(unraid.db_path)
    assert c._deedoop_paced == unraid.db_path
    db.watch(c, stop=lambda: False)  # a job's stop check keeps the pacing
    assert c._deedoop_paced == unraid.db_path
    c.close()
    pool = db.Pool(unraid.db_path)
    p = pool.get()
    assert p._deedoop_paced is None
    assert db.web(p)._deedoop_paced is None
    pool.close()


def test_a_long_statement_pays_while_it_runs(unraid, monkeypatch):
    """One CREATE INDEX or DROP-sized statement is paid for in the middle,
    not only between statements."""
    indexpace.reset()
    budget = FakeBudget()
    monkeypatch.setattr(indexpace, "_make_budget", lambda path: budget)
    _fake_io(monkeypatch)
    c = db.connect(unraid.db_path)
    c.execute("CREATE TABLE t(x)")
    c.execute("WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < 200000) "
              "INSERT INTO t SELECT randomblob(16) FROM n")
    before = budget.spent
    c.execute("CREATE INDEX t_x ON t(x)")
    assert budget.spent > before + 1_000_000  # the handler ran inside the statement, more than once
    c.close()
    indexpace.reset()


def test_the_budget_waits_when_spent():
    clock = [0.0]
    slept = []
    b = pace.Bucket(10_000_000, burst=0.0, clock=lambda: clock[0], sleep=lambda s: (slept.append(s), clock.__setitem__(0, clock[0] + s)))
    b.spend(20_000_000)
    assert abs(sum(slept) - 2.0) < 1e-6  # 20 MB at 10 MB/s: two seconds


def _proc_io(tmp_path, monkeypatch, text):
    f = tmp_path / "io"
    f.write_text(text)
    real = Path.read_text
    monkeypatch.setattr(Path, "read_text", lambda self, *a, **k: real(f) if str(self).endswith("/io") else real(self, *a, **k))


def test_writes_count_twice(tmp_path, monkeypatch):
    _proc_io(tmp_path, monkeypatch, "rchar: 1\nwchar: 1\nread_bytes: 100\nwrite_bytes: 50\ncancelled_write_bytes: 10\n")
    now = indexpace._io_so_far(1)
    assert indexpace._cost((0, 0, 0, 0), now) == 100 + 2 * 40


def test_io_through_the_share_layer_is_paid_for(tmp_path, monkeypatch):
    """/config through /mnt/user (Unraid's default) is a FUSE file: shfs reads
    and writes the disk, and this thread's storage counters stay at 0. 0.47.0
    paced nothing there and a user's server stopped answering (2026-12-16)."""
    _proc_io(tmp_path, monkeypatch, "rchar: 300000000\nwchar: 100000000\nread_bytes: 0\nwrite_bytes: 0\n")
    now = indexpace._io_so_far(1)
    assert indexpace._cost((0, 0, 0, 0), now) == 300_000_000 + 2 * 100_000_000


def test_psi_is_read_for_the_whole_server(tmp_path):
    (tmp_path / "pressure").mkdir()
    (tmp_path / "pressure" / "io").write_text("some avg10=70.00 avg60=1 avg300=1 total=1\n"
                                              "full avg10=55.50 avg60=1 avg300=1 total=1\n")
    (tmp_path / "pressure" / "memory").write_text("some avg10=0.00 avg60=0 avg300=0 total=0\n"
                                                  "full avg10=0.00 avg60=0 avg300=0 total=0\n")
    strain = host_strain(tmp_path)
    assert strain == {"io": 55.5, "memory": 0.0}
    assert pace.strained(strain)
    assert "56%" in pace.describe_strain(strain)
    assert pace.strained({"io": 25.0}, calm=True)       # a wait goes on until under half the limit
    assert not pace.strained({"io": 25.0})              # but 25% alone does not start one
    assert not pace.strained({"io": 10.0, "memory": 1.0}, calm=True)
    assert pace.strained({"memory": 12.0})


def test_without_psi_waiting_programs_count(tmp_path):
    (tmp_path / "stat").write_text("cpu 1 2 3\nprocs_running 2\nprocs_blocked 11\n")
    assert host_strain(tmp_path) == {"blocked": 11.0}
    assert pace.strained(host_strain(tmp_path))
    assert host_strain(tmp_path / "none") == {}


def test_index_work_waits_while_the_server_struggles(unraid, monkeypatch):
    indexpace.reset()
    monkeypatch.setattr(indexpace, "_make_budget", lambda path: FakeBudget())
    _fake_io(monkeypatch)
    monkeypatch.setattr(indexpace, "STRAIN_WAIT_SECONDS", 0)
    figures = iter([{"io": 90.0}, {"io": 60.0}, {"io": 30.0}, {"io": 5.0}])
    looks = []

    def strain(proc="/proc"):
        looks.append(1)
        return next(figures, {"io": 0.0})
    monkeypatch.setattr(pace, "host_strain", strain)
    indexpace.charge(unraid.db_path)
    assert len(looks) == 4  # held at 90, 60 and 30 (not yet under half the limit), went on at 5
    indexpace.charge(unraid.db_path)
    assert len(looks) == 4  # looked at once a second at most
    indexpace.reset()


def test_a_stopping_job_does_not_wait_for_calm(unraid, monkeypatch):
    indexpace.reset()
    monkeypatch.setattr(indexpace, "STRAIN_WAIT_SECONDS", 0)
    monkeypatch.setattr(pace, "host_strain", lambda proc="/proc": {"io": 99.0})
    indexpace.wait_for_calm(stop=lambda: True, force=True)  # returns instead of waiting forever
    indexpace.reset()


def test_unpausable_steps_wait_for_calm_first():
    """Every one-transaction CREATE INDEX of an upgrade starts only when the
    server is calm (db._lean_pairs). It drops nothing big any more."""
    src = (ROOT / "db.py").read_text()
    body = src[src.index("def _lean_pairs(conn"):src.index("def ", src.index("def _lean_pairs(conn") + 10)]
    for step in ('conn.execute(stmt)',):
        before = body[:body.index(step)]
        assert before.rstrip().count("wait_for_calm(force=True)") >= 1, step
        assert before.rfind("wait_for_calm(force=True)") > before.rfind("COMMIT"), step


def test_the_target_follows_setup_even_at_full_speed():
    indexpace.set_target({"scan_pace": "full", "busy_target_pct": 30})
    assert indexpace._target == 30
    indexpace.set_target({})
    assert indexpace._target == pace.DEFAULT_BUSY_PCT


def test_nothing_turns_the_pacing_off():
    """The guard: only db.py opens unpaced connections (the web pages' pool and
    its side connection) or replaces a connection's progress handler."""
    for f in ROOT.rglob("*.py"):
        text = f.read_text()
        if f.name in ("db.py",):
            assert len(re.findall(r"paced=False", text)) == 2, "only the pages' pool and side connection"
            continue
        assert "paced=False" not in text, f"{f}: work connections are always paced (indexpace.py)"
        assert "set_progress_handler" not in text, f"{f}: replaces the pacing handler; use db.watch"
        assert "sqlite3.connect(" not in text, f"{f}: open the index with db.connect"


def test_activity_counts_what_paced_work_moved(unraid, monkeypatch):
    indexpace.reset()
    monkeypatch.setattr(indexpace, "_make_budget", lambda path: FakeBudget())
    monkeypatch.setattr(indexpace, "CHECK_SECONDS", 0)
    seen = iter([(0, 0, 0, 0), (0, 5_000_000, 0, 1_000_000), (0, 9_000_000, 0, 1_000_000)])
    monkeypatch.setattr(indexpace, "_io_so_far", lambda tid: next(seen))
    for _ in range(3):
        indexpace.charge(unraid.db_path)
    a = indexpace.activity()
    assert (a["read"], a["written"], a["calm_wait"]) == (9_000_000, 1_000_000, None)
    assert "read 9.0 MB" in indexpace.describe_activity()
    indexpace.reset()
    assert indexpace.activity()["read"] == 0


def test_the_index_never_steps_aside_from_its_own_reads_through_the_share_layer(unraid, monkeypatch):
    """Behind /mnt/user (shfs), kernel block-device readahead (e.g. 128 KB+ per
    4 KB SQLite page) and unpaced web-UI reads make diskstats - share_reads()
    falsely fire 'another program' on deedoop's own random B-tree reads, stalling
    index work 4-5 min out of every 5 (scan #48). Behind shfs, the index
    governor keeps the busy target without step-aside; on a direct disk mount,
    step-aside stays active."""
    indexpace.reset()
    monkeypatch.setattr(indexpace, "_drives", lambda path: ["sdz"])
    monkeypatch.setattr(pace, "busy_ms", lambda devices, proc="/proc": {"sdz": 0})
    drive = [0]
    monkeypatch.setattr(pace, "drive_io", lambda devices, proc="/proc": (drive[0], 0))
    monkeypatch.setattr(pace, "_io_read_bytes", lambda path: 0)

    # Behind shfs: busy-target governor stays active, step-aside (others) is off.
    monkeypatch.setattr(indexpace, "_share", lambda path: True)
    budget = indexpace._make_budget(unraid.db_path)
    assert isinstance(budget, pace.Governor)
    assert budget.others is None

    # Direct mount: step-aside stays active and sees external readers.
    monkeypatch.setattr(indexpace, "_share", lambda path: False)
    direct = indexpace._make_budget(unraid.db_path)
    assert isinstance(direct, pace.Governor)
    assert direct.others is not None
    seen = direct.others()
    drive[0] += 5_000_000
    assert direct.others() - seen == 5_000_000
    indexpace.reset()


def test_a_files_reads_are_not_charged_to_the_index_again(unraid, monkeypatch):
    """A disk thread hashes a file (paid for by its disk's pace), then saves the
    hash: the index's budget pays for the save, not for the file."""
    indexpace.reset()
    budget = FakeBudget()
    monkeypatch.setattr(indexpace, "_make_budget", lambda path: budget)
    monkeypatch.setattr(indexpace, "_share", lambda path: False)
    monkeypatch.setattr(indexpace, "CHECK_SECONDS", 0)
    io = [0]
    monkeypatch.setattr(indexpace, "_io_so_far", lambda tid: (io[0], io[0], 0, 0))
    indexpace.charge(unraid.db_path)
    pace.spend(500_000_000)
    io[0] += 500_000_000 + 64_000  # the file, then a few index pages
    indexpace.charge(unraid.db_path)
    assert budget.spent == 64_000
    indexpace.reset()


def test_the_heartbeat_learns_how_long_index_work_waited(monkeypatch):
    indexpace.reset()
    indexpace._noted_wait(100.0, "aside")
    indexpace._noted_wait(20.0, "pace")
    import threading
    got = indexpace.thread_waits()[str(threading.get_ident())]
    assert got == {"waited": 120.0, "why": "aside"}
    assert indexpace.thread_waits(time.time() + indexpace.WAIT_WINDOW + 1) == {}
    indexpace.reset()


def test_startup_and_web_app_load_and_refresh_busy_target_pct(unraid, tmp_path):
    from deedoop.__main__ import _load_index_pace
    from deedoop.web.app import create_app
    from tests.conftest import ensure_admin
    from tests.test_web import SignedInClient

    try:
        # Missing web DB is a safe no-op.
        indexpace.set_target(50)
        _load_index_pace(tmp_path / "missing.db")
        assert indexpace._target == 50

        # Saved target is loaded before db.init() and on create_app().
        wconn = db.connect_web(unraid.db_path)
        try:
            db.set_settings(wconn, {"busy_target_pct": 25})
        finally:
            wconn.close()

        indexpace.set_target(50)
        _load_index_pace(unraid.db_path)
        assert indexpace._target == 25

        indexpace.set_target(50)
        ensure_admin(unraid)
        app = create_app(unraid, start_worker=False)
        assert indexpace._target == 25

        # Saving settings in the web UI updates indexpace immediately.
        with SignedInClient(app, unraid) as client:
            r = client.post(
                "/setup/settings",
                data={
                    "disk_mode": "single",
                    "schedule_start": "01:00",
                    "schedule_end": "07:00",
                    "min_size": "1",
                    "gentle_limit": "busy",
                    "busy_target_pct": "70",
                },
                follow_redirects=False,
            )
            assert r.status_code == 303
        assert indexpace._target == 70
    finally:
        indexpace.set_target(pace.DEFAULT_BUSY_PCT)
        indexpace.reset()


def test_dead_threads_are_pruned_from_seen_waits_and_queries(unraid, monkeypatch):
    import threading

    indexpace.reset()
    try:
        monkeypatch.setattr(indexpace, "_make_budget", lambda path: FakeBudget())
        monkeypatch.setattr(indexpace, "PRUNE_SECONDS", 10_000.0)
        monkeypatch.setattr(db, "QUERY_PRUNE_SECONDS", 10_000.0)
        _fake_io(monkeypatch)

        ids = {}

        def worker_fn():
            ids["native"] = threading.get_native_id()
            ids["ident"] = threading.get_ident()
            indexpace.charge(unraid.db_path)
            indexpace._noted_wait(1.0, "pace")
            db._tick()

        t = threading.Thread(target=worker_fn)
        t.start()
        t.join(5)
        assert not t.is_alive()

        assert ids["native"] in indexpace._seen
        assert ids["ident"] in indexpace._waits
        assert ids["ident"] in db._queries

        # Now run pruning via charge / thread_waits / activity.
        monkeypatch.setattr(indexpace, "PRUNE_SECONDS", 0.0)
        monkeypatch.setattr(db, "QUERY_PRUNE_SECONDS", 0.0)
        indexpace.charge(unraid.db_path)
        db._tick()
        assert ids["native"] not in indexpace._seen
        assert ids["ident"] not in indexpace._waits
        assert ids["ident"] not in db._queries
        assert threading.get_native_id() in indexpace._seen
        assert threading.get_ident() in db._queries
    finally:
        db._queries.pop(threading.get_ident(), None)
        indexpace.reset()


def test_charge_releases_lock_while_sleeping_and_wakes_on_stop(unraid, monkeypatch):
    import threading

    indexpace.reset()
    try:
        monkeypatch.setattr(indexpace, "CHECK_SECONDS", 0)
        io = [0]

        def fake_io(tid):
            io[0] += 1_000_000
            return (io[0], io[0], 0, 0)

        monkeypatch.setattr(indexpace, "_io_so_far", fake_io)
        monkeypatch.setattr(indexpace, "_share", lambda path: False)

        in_sleep = threading.Event()
        gov = pace.Governor(lambda: None, 50, others=lambda: 0)
        gov.aside_until = time.monotonic() + 15.0  # 15s step-aside wait

        orig_adjust = gov._adjust

        def adjust_and_signal():
            orig_adjust()
            if gov.aside:
                in_sleep.set()

        gov._adjust = adjust_and_signal
        monkeypatch.setattr(indexpace, "_make_budget", lambda path: gov)

        stop = threading.Event()
        err = []

        def run_charge():
            try:
                indexpace.charge(unraid.db_path, stop=stop.is_set)  # prime _seen for this thread
                indexpace.charge(unraid.db_path, stop=stop.is_set)
            except Exception as e:
                err.append(e)

        t = threading.Thread(target=run_charge)
        t.start()
        assert in_sleep.wait(2.0), "charge() never entered step-aside sleep"
        # Give the thread a moment to release _lock and enter ev.wait()
        time.sleep(0.05)

        # _lock must NOT be held while sleeping: set_target() and activity() complete promptly.
        t0 = time.monotonic()
        indexpace.set_target(30)
        act = indexpace.activity()
        assert time.monotonic() - t0 < 0.5
        assert act["read"] >= 1_000_000

        # Stopping interrupts the 15s step-aside wait immediately.
        t1 = time.monotonic()
        stop.set()
        t.join(2.0)
        assert not t.is_alive()
        assert time.monotonic() - t1 < 1.0
        assert not err
    finally:
        indexpace.set_target(pace.DEFAULT_BUSY_PCT)
        indexpace.reset()


def test_compactor_make_way_interrupts_step_aside_wait_promptly(unraid, monkeypatch):
    import threading

    from deedoop import compact
    from deedoop.compact import Compactor

    indexpace.reset()
    try:
        monkeypatch.setattr(indexpace, "CHECK_SECONDS", 0)
        io = [0]

        def fake_io(tid):
            io[0] += 1_000_000
            return (io[0], io[0], 0, 0)

        monkeypatch.setattr(indexpace, "_io_so_far", fake_io)
        monkeypatch.setattr(indexpace, "_share", lambda path: False)

        in_sleep = threading.Event()
        gov = pace.Governor(lambda: None, 50, others=lambda: 0)
        gov.aside_until = time.monotonic() + 15.0
        orig_adjust = gov._adjust

        def adjust_and_signal():
            orig_adjust()
            if gov.aside:
                in_sleep.set()

        gov._adjust = adjust_and_signal
        monkeypatch.setattr(indexpace, "_make_budget", lambda path: gov)
        monkeypatch.setattr(compact, "plan", lambda st: ("reclaim", "test"))

        class SlowCompactor(Compactor):
            def _reclaim(self, conn):
                # Prime _seen then run a long paced query inside the real Compactor.run_once() connection.
                conn.execute("WITH RECURSIVE n(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM n WHERE x < 500000) "
                             "SELECT SUM(x) FROM n").fetchall()
                return True

        comp = SlowCompactor(unraid.db_path)
        comp.last_activity -= compact.IDLE_SECONDS + 1
        assert comp.maybe_start()
        assert in_sleep.wait(2.0), "compactor query never entered step-aside sleep"
        time.sleep(0.05)

        t0 = time.monotonic()
        comp.make_way()
        comp.wait(2.0)
        assert not comp.running()
        assert time.monotonic() - t0 < 1.0
    finally:
        indexpace.reset()


def test_charge_with_real_make_budget_does_not_deadlock(unraid, monkeypatch):
    """_spend_budget builds _budget via _make_budget outside _lock so _make_budget
    reading _target under _lock can never self-deadlock."""
    indexpace.reset()
    try:
        _fake_io(monkeypatch, step=64_000)
        monkeypatch.setattr(indexpace, "_share", lambda path: False)
        monkeypatch.setattr(indexpace, "_drives", lambda path: [])
        indexpace.charge(unraid.db_path)  # prime _seen
        indexpace.charge(unraid.db_path)  # triggers real _make_budget -> Bucket
        assert indexpace._budget is not None
    finally:
        indexpace.reset()
