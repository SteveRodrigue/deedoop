"""The scan's job queue (v0.13.0): one job is one phase on one disk, and a
disk goes on to its next phase as soon as it finished the last one, without
waiting for the other disks."""

import os
import threading
import time
from collections import Counter

import pytest

from deedoop import db, engine
from deedoop.control import Control, Status, Stopped, progress_view
from deedoop.engine import Scan, ScanContext, Step, run_scan
from tests.conftest import write


def fake_scan(tmp_path, disks, phases, worker, settings=None, candidates=None):
    """A scan over fake disks whose phases call ``worker`` with one fake row."""
    path = tmp_path / "queue.db"
    if not path.exists():
        db.init(path)
    st = Status()
    st.reset(job=1, type="scan", phase="starting")
    st.set(per_disk=True, plan=[*phases, "group"])
    ctx = ScanContext(path, tmp_path, 1, Control(), st)
    conn = db.connect(path)
    s = {"disk_mode": "parallel", "parallel_disks": 2, "scan_pace": "full", **(settings or {})}
    scan = Scan(ctx, conn, s, list(disks))
    rows = candidates or (lambda c, d: [{"size": 1, "disk": x} for x in disks if d in (None, x)])
    return scan, [Step(p, rows, worker) for p in phases]


def test_a_free_slot_takes_the_next_phase_of_a_disk_that_is_ready(tmp_path):
    """A user's example: 2 at a time, 4 disks. Once disk 1 has walked and disks 3
    and 4 have started, disk 1 reads its photos while disk 2 is still walking."""
    disk1_on_photos = threading.Event()
    events, running, peak = [], set(), [0]
    lock = threading.Lock()

    def worker(ctx, disk, phase, rows, settings):
        with lock:
            assert disk not in {d for d, _ in running}  # never two jobs on one disk
            running.add((disk, phase))
            peak[0] = max(peak[0], len(running))
            events.append(("start", disk, phase))
        if (disk, phase) == ("disk1", "hash_image"):
            disk1_on_photos.set()
        if (disk, phase) == ("disk2", "walk"):
            # A barrier would wait for this walk before any disk starts its photos.
            assert disk1_on_photos.wait(10), "disk 1 waited for disk 2's walk"
        with lock:
            running.discard((disk, phase))
            events.append(("end", disk, phase))

    scan, steps = fake_scan(tmp_path, ["disk1", "disk2", "disk3", "disk4"], ["walk", "hash_image"], worker)
    engine.run_queue(scan, steps)
    assert peak[0] == 2
    assert events.index(("start", "disk1", "hash_image")) < events.index(("end", "disk2", "walk"))
    # Walks go first: the earliest phase wins a free slot.
    assert events.index(("start", "disk3", "walk")) < events.index(("start", "disk1", "hash_image"))
    assert Counter((e[1], e[2]) for e in events if e[0] == "end") == Counter(
        {(d, p): 1 for d in ("disk1", "disk2", "disk3", "disk4") for p in ("walk", "hash_image")})


def test_one_disk_at_a_time_runs_phase_by_phase(tmp_path):
    order = []
    scan, steps = fake_scan(tmp_path, ["disk1", "disk2"], ["walk", "hash_partial", "hash_full"],
                            lambda ctx, disk, phase, rows, s: order.append((disk, phase)), {"disk_mode": "single"})
    engine.run_queue(scan, steps)
    assert order == [("disk1", "walk"), ("disk2", "walk"), ("disk1", "hash_partial"), ("disk2", "hash_partial"),
                     ("disk1", "hash_full"), ("disk2", "hash_full")]


def test_catch_up_jobs_always_end(tmp_path):
    """Every job finds work, so every cross-disk phase is caught up again after
    each feeding phase elsewhere; the queue still ends, as catch-ups only go
    to later phases."""
    runs = Counter()
    scan, steps = fake_scan(tmp_path, ["disk1", "disk2", "disk3"], ["walk", "hash_partial", "hash_full", "hash_stream"],
                            lambda ctx, disk, phase, rows, s: runs.update([phase]) or 1, {"parallel_disks": 3})
    engine.run_queue(scan, steps)
    assert runs["walk"] == 3 and 3 <= runs["hash_partial"] <= 9 and runs["hash_stream"] < 50


def test_a_disk_done_early_catches_up_with_copies_found_later(unraid, conn, monkeypatch):
    """disk1 finishes its hashes before disk2 has walked: the copy disk2 holds
    is still found, by a catch-up job on disk1, not by waiting."""
    data = os.urandom(300_000)
    write(unraid.mnt / "disk1/Photos/a.bin", data)
    write(unraid.mnt / "disk2/Photos/copy.bin", data)
    db.set_settings(conn, {"shares": ["Photos"], "disk_mode": "parallel", "parallel_disks": 2,
                           "scanners": {"photo": False, "video": False, "audio": False, "archive": False}})
    disk1_done = threading.Event()
    real_walk, real_candidates = engine.walk_root, engine._candidates

    def candidates(c, phase, min_size, disk=None):
        rows = real_candidates(c, phase, min_size, disk=disk)
        if phase == "hash_full":  # disk1 got there: one list for every disk
            disk1_done.set()
        return rows

    def walk(c, root, *a, **k):
        if root["disk"] == "disk2":
            assert disk1_done.wait(10), "disk1 waited for disk2's walk"
        return real_walk(c, root, *a, **k)

    monkeypatch.setattr(engine, "_candidates", candidates)
    monkeypatch.setattr(engine, "walk_root", walk)
    st = Status()
    st.reset(job=1, type="scan", phase="starting")
    summary = run_scan(ScanContext(unraid.db_path, unraid.mnt, db.enqueue_job(conn, "scan"), Control(), st))
    assert summary["groups"] == 1
    log = [m for _, _, m in st.recent_log(100)]
    assert any(m.startswith("disk1: Quick hashing") and "catch-up" in m for m in log), log
    assert any(m.startswith("disk2: Walking folders finished in") for m in log)
    assert "walk" in st.raw()["phase_times"]


def test_status_shows_each_disks_own_phase(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    st = Status()
    st.reset(job=1, type="scan", phase="starting")
    st.set(per_disk=True, plan=["walk", "hash_image", "hash_partial", "group"])
    st.set(phase="walk")
    st.disk("disk1", pos=1)
    st.disk_phase("disk1", "hash_image", todo_files=10, todo_bytes=1000)
    st.disk("disk2", pos=0)
    st.disk_phase("disk2", "walk")
    clock[0] += 60
    st.add("disk1", "done_bytes", 250)
    st.add("disk2", "walked", 40)
    v = progress_view(st.snapshot(), clock[0], last={"disks": {"disk2": {"walked": 80}}})
    assert (v["phase_no"], v["phase_hi"], v["phase_count"], v["busy"]) == (1, 2, 4, 2)
    d1, d2 = v["disks"]["disk1"], v["disks"]["disk2"]
    assert (d1["phase_no"], d1["pct"], d1["unit"], d1["eta"]) == (2, 25.0, "bytes", "about 3 min left")
    assert (d2["phase_no"], d2["todo"], d2["pct"]) == (1, 80, 50.0)  # the last scan's count for this disk
    assert [s["state"] for s in v["segments"]] == ["now", "now", "todo", "todo"]
    assert v["segments"][0]["pct"] == 50.0  # one of two disks is through walking
    # Same phase on every busy disk: totals and an ETA for the scan, as before the queue.
    st.disk_phase_done("disk2")
    st.disk("disk2", pos=3)
    v = progress_view(st.snapshot(), clock[0])
    assert (v["phase_no"], v["phase_hi"], v["phase_name"], v["pct"]) == (2, 2, "Reading photos", 25.0)
    assert st.raw()["disk_times"]["disk2"]["walk"] == 60.0
    # Leaving the queue: the groups are one phase for the whole scan again.
    st.set(phase="group", per_disk=False)
    v = progress_view(st.snapshot(), clock[0])
    assert (v["phase_no"], v["phase_count"]) == (4, 4) and "per_disk" not in v


def test_a_scan_stopped_mid_queue_resumes_and_finishes(unraid, conn, monkeypatch):
    """Found live (v0.13.0): after a restart mid-scan, scan #6 sat on "waiting
    for a free slot" and "looking for work". The resumed queue must run to the
    end and find what a scan from scratch finds."""
    data = os.urandom(300_000)
    for d in ("disk1", "disk2"):
        write(unraid.mnt / f"{d}/Photos/copy.bin", data)
        write(unraid.mnt / f"{d}/Photos/{d}-only.bin", os.urandom(200_000 + len(d)))
    db.set_settings(conn, {"shares": ["Photos"], "disk_mode": "parallel", "parallel_disks": 2,
                           "scanners": {"photo": False, "video": False, "audio": False, "archive": False}})
    jid = db.enqueue_job(conn, "scan")
    real = engine._hash_disk

    def stop_at_quick_hash(ctx, disk, phase, rows, settings):
        ctx.control.stop("shutdown")  # as a container restart does
        return real(ctx, disk, phase, rows, settings)

    monkeypatch.setattr(engine, "_hash_disk", stop_at_quick_hash)
    first = Control()
    with pytest.raises(Stopped):
        run_scan(ScanContext(unraid.db_path, unraid.mnt, jid, first, Status()))
    monkeypatch.setattr(engine, "_hash_disk", real)

    out: dict = {}
    st = Status()
    st.reset(job=jid, type="scan", phase="starting")
    t = threading.Thread(target=lambda: out.update(
        summary=run_scan(ScanContext(unraid.db_path, unraid.mnt, jid, Control(), st))), daemon=True)
    t.start()
    t.join(30)
    assert not t.is_alive(), f"the resumed scan hangs: {st.raw().get('disks')}"
    assert out["summary"]["groups"] == 1
    disks = st.raw()["disks"]
    assert {d["state"] for d in disks.values()} == {"finished"}
    assert not any(d.get("busy") for d in disks.values())


def test_each_disk_finds_its_own_files_and_shares_cross_disk_lists(tmp_path):
    """A phase that reads only the disk's own files: each disk looks on its own.
    A cross-disk phase compares every disk: one search, shared out."""
    calls = Counter()
    disks = ["disk1", "disk2", "disk3", "disk4"]

    def rows(c, d):
        calls[d] += 1
        return [{"size": 1, "disk": x} for x in disks if d in (None, x)]

    scan, steps = fake_scan(tmp_path, disks, ["metadata", "hash_full"], lambda *a: None, candidates=rows)
    engine.run_queue(scan, steps)
    assert calls == Counter({"disk1": 1, "disk2": 1, "disk3": 1, "disk4": 1, None: 1})


def test_a_disk_never_waits_for_another_disks_search(tmp_path):
    """Found live (v0.14.2): with a list shared by every disk, disk1 waited for
    the search disk2 had started, then searched again; the other disks waited
    for a slot meanwhile. disk1 must go through its phases while disk2 is
    still looking through the index."""
    disk2_searching, disk1_done = threading.Event(), threading.Event()
    order = []

    def rows(c, d):
        if d == "disk2":
            disk2_searching.set()
            assert disk1_done.wait(10), "disk1 waited for disk2's search"
        return [{"size": 1, "disk": d}]

    def worker(ctx, disk, phase, rows, settings):
        order.append((disk, phase))
        if (disk, phase) == ("disk1", "sidecars"):
            disk1_done.set()

    scan, steps = fake_scan(tmp_path, ["disk1", "disk2"], ["metadata", "sidecars"], worker, candidates=rows)
    engine.run_queue(scan, steps)
    assert disk2_searching.is_set() and order.index(("disk1", "sidecars")) < order.index(("disk2", "metadata"))


def test_a_disk_looking_through_the_index_shows_as_working(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    st = Status()
    st.reset(job=1, type="scan", phase="starting")
    st.set(per_disk=True, plan=["walk", "hash_image", "group"])
    st.set(phase="walk")
    st.disk("disk1", pos=1)
    st.disk_finding("disk1", "hash_image", 2)
    clock[0] += 150
    v = progress_view(st.snapshot(), clock[0])
    d1 = v["disks"]["disk1"]
    assert d1["finding"] and d1["phase_no"] == 2 and d1["finding_for"] == "2 min" and v["busy"] == 1
    st.disk_phase("disk1", "hash_image", todo_files=3)
    assert not progress_view(st.snapshot(), clock[0])["disks"]["disk1"].get("finding")


def test_stop_interrupts_a_long_candidate_query(tmp_path):
    scan, steps = fake_scan(tmp_path, ["disk1"], ["hash_full"], lambda *a: None)

    def slow(c, d):  # a query that would run for a long time
        return c.execute("WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n) "
                         "SELECT COUNT(*) FROM n").fetchall()

    steps = [Step("hash_full", slow, lambda *a: None)]
    threading.Timer(0.3, scan.ctx.control.stop, args=("stopped",)).start()
    t0 = time.monotonic()
    with pytest.raises(Stopped):
        engine.run_queue(scan, steps)
    assert time.monotonic() - t0 < 10


def test_a_busy_disk_shows_a_clock_that_moves(monkeypatch):
    # One long file (a big zip, a long video) must not look frozen: time in the
    # phase, and on the current file once it takes a while.
    clock = [1000.0]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    st = Status()
    st.reset(job=1, type="scan", phase="starting")
    st.set(per_disk=True, plan=["walk", "archives", "group"])
    st.set(phase="walk")
    st.disk("disk1", pos=1)
    st.disk_phase("disk1", "archives", todo_files=1, todo_bytes=10)
    st.disk("disk1", current="/mnt/disk1/takeout-001.zip")
    clock[0] += 5
    d1 = progress_view(st.snapshot(), clock[0])["disks"]["disk1"]
    assert d1["elapsed"] == "5 s" and "on_file" not in d1  # a quick file shows no file clock
    clock[0] += 120
    st.disk("disk1", current="/mnt/disk1/takeout-001.zip")  # the same file again keeps its clock
    d1 = progress_view(st.snapshot(), clock[0])["disks"]["disk1"]
    assert d1["elapsed"] == "2 min" and d1["on_file"] == "2 min"
    st.disk("disk1", current="/mnt/disk1/takeout-002.zip")
    assert "on_file" not in progress_view(st.snapshot(), clock[0])["disks"]["disk1"]


def test_a_phase_with_nothing_to_count_shows_its_time(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    st = Status()
    st.reset(job=1, type="scan", phase="starting")
    st.set(plan=["walk", "group"])
    st.set(phase="group")
    clock[0] += 90
    v = progress_view(st.snapshot(), clock[0], last_times={"group": 600})
    assert v["pct"] is None and v["elapsed"] == "1 min" and v["last_took"] == "10 min"


def test_finding_similar_photos_shows_its_step_and_progress(monkeypatch):
    # The last phase runs for the whole scan: its step and share of the work
    # show, and a new phase starts with neither.
    clock = [1000.0]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    st = Status()
    st.reset(job=1, type="scan", phase="starting")
    st.set(plan=["walk", "group"])
    st.set(phase="similar")
    st.set(step="comparing 678,400 photos", unit="steps", done=3, todo=12)
    v = progress_view(st.snapshot(), clock[0])
    assert (v["phase_no"], v["unit"], v["pct"]) == (2, "steps", 25.0)
    st.set(phase="media_pairs")
    live = st.snapshot()
    assert (live["step"], live["todo"], live["unit"]) == ("", 0, "")


def test_a_failed_job_stops_only_its_own_disk(tmp_path):
    # A user's scan #9: one disk's job failed, the queue stopped taking jobs while
    # disk 1 kept walking, and the idle disks showed "waiting for a free slot".
    done = []

    def worker(ctx, disk, phase, rows, settings):
        if (disk, phase) == ("disk2", "archives"):
            raise UnicodeEncodeError("utf-8", "x", 0, 1, "surrogates not allowed")
        if (disk, phase) == ("disk1", "walk"):
            time.sleep(0.3)  # the long walk: the other slot must keep working meanwhile
        done.append((disk, phase))

    scan, steps = fake_scan(tmp_path, ["disk1", "disk2", "disk3", "disk4"], ["walk", "archives", "hash_image"],
                            worker)
    failures = engine.run_queue(scan, steps)
    assert [type(e) for e in failures] == [UnicodeEncodeError]
    assert {(d, p) for d in ("disk1", "disk3", "disk4") for p in ("walk", "archives", "hash_image")} <= set(done)
    assert ("disk2", "hash_image") not in done  # its later phases would read what it did not write
    live = scan.ctx.status.snapshot()
    d2 = live["disks"]["disk2"]
    assert d2["state"] == "stopped by an error" and "UnicodeEncodeError" in d2["failed"]
    assert {live["disks"][d]["state"] for d in ("disk1", "disk3", "disk4")} == {"finished"}
    lines = [m for _, level, m in scan.ctx.status.log_since(0)[0] if level == "error"]
    assert any(m.startswith("disk2: Opening archives failed") for m in lines)


def test_a_disk_only_waits_for_a_slot_when_every_slot_is_busy(tmp_path):
    seen = []

    def worker(ctx, disk, phase, rows, settings):
        live = ctx.status.snapshot()["disks"]
        seen.extend(v.get("state") for k, v in live.items() if not v.get("busy") and k != disk)

    scan, steps = fake_scan(tmp_path, ["disk1", "disk2", "disk3"], ["walk"], worker, {"parallel_disks": 3})
    engine.run_queue(scan, steps)
    assert "waiting for a free slot" not in seen
