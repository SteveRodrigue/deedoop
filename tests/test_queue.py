"""The scan's job queue (v0.13.0): one job is one phase on one disk, and a
disk goes on to its next phase as soon as it finished the last one, without
waiting for the other disks."""

import os
import threading
import time
from collections import Counter

from deedoop import db, engine
from deedoop.control import Control, Status, progress_view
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
    rows = candidates or (lambda c, d: [{"size": 1}])
    return scan, [Step(p, rows, worker) for p in phases]


def test_a_free_slot_takes_the_next_phase_of_a_disk_that_is_ready(tmp_path):
    """Steve's example: 2 at a time, 4 disks. Once disk 1 has walked and disks 3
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
        if (phase, disk) == ("hash_full", "disk1"):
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
