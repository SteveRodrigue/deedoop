"""Sharing the server while a scan runs (v0.12.0): I/O priority, a read cap per
disk, fewer index commits, and a benchmark proposal that leaves room for other
containers."""

import ctypes
import os
import platform
import sys
import threading
from pathlib import Path

import pytest

from deedoop import benchmark, db, engine, hashing, pace, worker
from deedoop.control import Control, Status
from deedoop.engine import ScanContext, run_scan
from tests.conftest import write
from tests.test_benchmark_proposal import add_bench
from tests.test_web import make_client


class FakeClock:
    def __init__(self):
        self.now = 1000.0
        self.slept = 0.0

    def __call__(self):
        return self.now

    def sleep(self, s):
        self.slept += s
        self.now += s


def test_bucket_averages_the_rate_after_a_short_burst():
    clock = FakeClock()
    b = pace.Bucket(10_000_000, burst=0.5, clock=clock, sleep=clock.sleep)
    for _ in range(25):           # 100 MB at 10 MB/s
        b.spend(4_000_000)
    assert 9.4 <= clock.slept <= 10.0  # 10 s, less the half-second burst


def test_gentle_caps_reads_and_full_speed_does_not():
    assert pace.limit_bytes({"scan_pace": "gentle", "read_limit_mbps": 40}) == 40_000_000
    assert pace.limit_bytes({"scan_pace": "gentle", "read_limit_mbps": 1}) == pace.MIN_LIMIT_MBPS * 1_000_000
    assert pace.limit_bytes({"scan_pace": "full", "read_limit_mbps": 40}) == 0
    assert pace.limit_bytes({}) == pace.DEFAULT_LIMIT_MBPS * 1_000_000  # missing or unknown: gentle
    assert pace.flush_seconds({"scan_pace": "gentle"}) > pace.flush_seconds({"scan_pace": "full"})
    assert db.DEFAULT_SETTINGS["scan_pace"] == "gentle"


def test_full_hash_spends_from_the_thread_bucket(tmp_path, monkeypatch):
    p = write(tmp_path / "big.bin", os.urandom(9 << 20))
    spent = []

    class Spy:
        def __init__(self, rate):
            pass

        def spend(self, n, files=0):
            spent.append(n)

    monkeypatch.setattr(pace, "Bucket", Spy)
    exp = hashing.Expected(p.stat().st_size, p.stat().st_mtime_ns)
    hashing.full_hash(str(p), exp)
    assert spent == []  # no cap outside a disk thread
    with pace.limited(10_000_000):
        hashing.full_hash(str(p), exp)
        hashing.partial_hash(str(p), exp)
    assert sum(spent) == (9 << 20) + 2 * hashing.EDGE


def test_each_disk_job_gets_its_own_cap(tmp_path):
    from tests.test_queue import fake_scan

    seen = {}

    def fn(ctx, disk, phase, rows, settings):
        seen[disk] = (threading.current_thread().name, getattr(pace._local, "bucket", None))

    scan, steps = fake_scan(tmp_path, ["disk1", "disk2"], ["walk"], fn,
                            {"disk_mode": "parallel", "parallel_disks": 2, "scan_pace": "gentle", "read_limit_mbps": 30})
    engine.run_queue(scan, steps)
    (_, b1), (_, b2) = seen["disk1"], seen["disk2"]
    assert b1 is not b2 and b1.rate == b2.rate == 30_000_000
    seen.clear()
    scan, steps = fake_scan(tmp_path, ["disk1"], ["walk"], fn, {"disk_mode": "single", "scan_pace": "full"})
    engine.run_queue(scan, steps)
    assert seen["disk1"][1] is None
    assert getattr(pace._local, "bucket", None) is None  # nothing left behind on the caller


def test_scan_log_says_how_the_scan_shares_the_server(unraid):
    write(unraid.mnt / "disk1/Photos/a.bin", b"x" * 1000)
    c = db.connect(unraid.db_path)
    db.set_settings(c, {"shares": ["Photos"], "read_limit_mbps": 25})
    jid = db.enqueue_job(c, "scan")
    c.close()
    st = Status()
    run_scan(ScanContext(unraid.db_path, unraid.mnt, jid, Control(), st))
    lines, _ = st.log_since(0)
    assert any("gentle" in str(x) and "25 MB/s per disk" in str(x) for x in lines)


@pytest.mark.skipif(not sys.platform.startswith("linux") or platform.machine() != "x86_64",
                    reason="ioprio syscalls checked on x86-64 Linux")
def test_set_io_priority_lowers_the_calling_thread_only():
    libc = ctypes.CDLL(None, use_errno=True)
    got = {}

    def run():
        got["ok"] = pace.set_io_priority("gentle")
        got["prio"] = libc.syscall(252, pace.IOPRIO_WHO_PROCESS, 0)  # ioprio_get
        got["child"] = []
        t = threading.Thread(target=lambda: got["child"].append(libc.syscall(252, pace.IOPRIO_WHO_PROCESS, 0)))
        t.start()
        t.join()

    t = threading.Thread(target=run)
    t.start()
    t.join()
    if not got["ok"]:
        pytest.skip("this kernel or sandbox refused ioprio_set")
    idle = pace.ioprio_value("gentle")
    assert got["prio"] == idle and got["child"] == [idle]  # threads started later inherit it
    assert pace.ioprio_value("full") == (pace.IOPRIO_CLASS_BE << pace.IOPRIO_CLASS_SHIFT) | 7


def test_job_process_lowers_io_priority_from_the_saved_pace(unraid, monkeypatch):
    calls = []
    monkeypatch.setattr(pace, "set_io_priority", calls.append)
    worker._lower_io_priority(unraid)
    c = db.connect(unraid.db_path)
    db.set_settings(c, {"scan_pace": "full"})
    c.close()
    worker._lower_io_priority(unraid)
    assert calls == ["gentle", "full"]


# -- the benchmark proposal ---------------------------------------------------------------

FOUR = {"disk_mode": "parallel", "parallel_disks": 4, "fastest_disks": 4, "hash_threads": 1}


def test_gentle_proposal_reads_at_most_two_disks_and_full_speed_all():
    assert benchmark.for_pace(FOUR, {"scan_pace": "gentle"})["parallel_disks"] == pace.SHARED_MAX_DISKS
    assert benchmark.for_pace(FOUR, {"scan_pace": "full"})["parallel_disks"] == 4
    old = {"disk_mode": "parallel", "parallel_disks": 4, "hash_threads": 1}  # saved before v0.12
    assert benchmark.for_pace(old, {"scan_pace": "gentle"})["parallel_disks"] == 2
    single = {"disk_mode": "single", "parallel_disks": 2, "fastest_disks": 1, "hash_threads": 1}
    assert benchmark.for_pace(single, {"scan_pace": "gentle"}) == single


def test_setup_proposes_two_disks_while_gentle_and_says_why(unraid):
    add_bench(unraid.db_path, FOUR)
    c = db.connect(unraid.db_path)
    db.set_settings(c, {"disk_mode": "parallel", "parallel_disks": 4})
    c.close()
    with make_client(unraid) as client:
        page = client.get("/setup").text
        assert "Gentle scans read at most 2 disks at once" in page and "the benchmark proposes 4" in page
        r = client.post("/setup/benchmark/apply", follow_redirects=True)
        assert "Disks read at once: 4 → 2" in r.text
        c = db.connect(unraid.db_path)
        assert db.get_settings(c)["parallel_disks"] == 2
        c.close()


def test_setup_saves_the_scan_pace_and_read_cap(unraid):
    with make_client(unraid) as client:
        page = client.get("/setup").text
        assert 'name="scan_pace" value="gentle" checked' in page and 'name="read_limit_mbps"' in page
        form = {"disk_mode": "single", "schedule_start": "01:00", "schedule_end": "07:00", "min_size": "1"}
        client.post("/setup/settings", data={**form, "scan_pace": "full", "read_limit_mbps": "99999"})
        c = db.connect(unraid.db_path)
        s = db.get_settings(c)
        assert (s["scan_pace"], s["read_limit_mbps"]) == ("full", pace.MAX_LIMIT_MBPS)
        r = client.post("/setup/settings", data={**form, "scan_pace": "turbo"}, follow_redirects=True)
        assert "Unknown scan speed" in r.text
        assert db.get_settings(c)["scan_pace"] == "full"
        c.close()


# -- where the index lives ----------------------------------------------------------------

MOUNTINFO = """\
22 27 0:21 / /proc rw,relatime - proc proc rw
540 520 0:45 {root} /config rw,noatime - {fstype} {source} rw
541 520 0:46 / /mnt ro,noatime - {fstype2} /dev/sdb1 ro
"""


def _mi(tmp_path, root, fstype, source):
    p = tmp_path / "mountinfo"
    p.write_text(MOUNTINFO.format(root=root, fstype=fstype, source=source, fstype2="xfs"))
    return str(p)


def test_index_on_the_array_through_mnt_user_gets_both_notes(tmp_path):
    mnt = tmp_path / "mnt"
    write(mnt / "disk3/appdata/deedoop/deedoop.db", b"")
    notes = pace.index_notes(Path("/config"), mnt, mountinfo=_mi(tmp_path, "/appdata/deedoop", "fuse.shfs", "shfs"))
    assert [n["level"] for n in notes] == ["err", "tip"]
    assert "on the array (disk3)" in notes[0]["text"] and "/mnt/cache/appdata/deedoop" in notes[1]["text"]


def test_index_on_the_cache_pool_needs_no_note(tmp_path):
    mnt = tmp_path / "mnt"
    write(mnt / "cache/appdata/deedoop/deedoop.db", b"")
    assert pace.index_notes(Path("/config"), mnt, mountinfo=_mi(tmp_path, "/appdata/deedoop", "btrfs", "/dev/nvme0n1p1")) == []
    assert pace.index_notes(Path("/config"), mnt, mountinfo=str(tmp_path / "missing")) == []


# -- the index on the array (no cache pool) -------------------------------------------------


def test_index_on_the_array_batches_scan_writes_in_memory(unraid, monkeypatch):
    for i in range(30):
        write(unraid.mnt / f"disk1/Photos/f{i}.bin", b"same" * 100)
    c = db.connect(unraid.db_path)
    db.set_settings(c, {"shares": ["Photos"]})
    jid = db.enqueue_job(c, "scan")
    c.close()
    monkeypatch.setattr(pace, "index_on_array", lambda config_dir, mnt: True)
    seen = []
    real_connect = db.connect

    def connect(path):
        conn = real_connect(path)
        seen.append(conn.execute("PRAGMA wal_autocheckpoint").fetchone()[0])
        return conn

    monkeypatch.setattr(db, "connect", connect)
    st = Status()
    run_scan(ScanContext(unraid.db_path, unraid.mnt, jid, Control(), st))
    lines, _ = st.log_since(0)
    assert any("index on the array, so results are written about once a minute" in str(x) for x in lines)
    assert seen and set(seen) == {pace.ARRAY_AUTOCHECKPOINT_PAGES}
    assert db.AUTOCHECKPOINT_PAGES == db.DEFAULT_AUTOCHECKPOINT_PAGES  # put back for the rest of the process
    c = real_connect(unraid.db_path)
    assert c.execute("SELECT COUNT(*) FROM hashes WHERE kind = 'blake3'").fetchone()[0] == 30  # all written at the end
    c.close()


def test_array_flush_is_once_a_minute_whatever_the_pace():
    assert pace.flush_seconds({"scan_pace": "full"}, on_array=True) == pace.ARRAY_FLUSH_SECONDS == 60
    assert pace.flush_seconds({"scan_pace": "gentle"}, on_array=False) == pace.GENTLE_FLUSH_SECONDS


def test_thumbnail_cache_can_move_but_never_onto_mnt(tmp_path, monkeypatch):
    from deedoop import config

    monkeypatch.setenv("DEEDOOP_CONFIG", str(tmp_path / "config"))
    monkeypatch.setenv("DEEDOOP_MNT", str(tmp_path / "mnt"))
    monkeypatch.setenv("DEEDOOP_THUMBS", "/tmp/deedoop-thumbs")
    monkeypatch.setenv("DEEDOOP_THUMB_CACHE_MB", "256")
    cfg = config.load()
    assert cfg.thumbs_dir == Path("/tmp/deedoop-thumbs") and cfg.thumb_cache_bytes == 256 << 20
    monkeypatch.setenv("DEEDOOP_THUMBS", str(tmp_path / "mnt/disk1/thumbs"))  # SC2: nothing written on /mnt
    monkeypatch.setenv("DEEDOOP_THUMB_CACHE_MB", "lots")
    cfg = config.load()
    assert cfg.thumbs_dir == tmp_path / "config/thumbs" and cfg.thumb_cache_bytes == 1024 << 20
    # ".." segments cannot escape into /mnt.
    monkeypatch.setenv("DEEDOOP_THUMBS", str(tmp_path / "other" / ".." / "mnt" / "disk1" / "thumbs"))
    assert config.load().thumbs_dir == tmp_path / "config/thumbs"


# -- the in-app guide ----------------------------------------------------------------------


def test_checklist_marks_what_to_change_on_the_array(tmp_path):
    cfg_dir = tmp_path / "config"
    place = {"array": ["disk1"], "shfs": True}
    rows = pace.array_checklist(place, {"scan_pace": "full"}, cfg_dir / "thumbs", cfg_dir, 4)
    assert [r["ok"] for r in rows] == [False, False, False, False]
    assert not any("/tmp" in r["fix"] for r in rows)  # never a tip to keep files in RAM (Safe first)
    rows = pace.array_checklist({"array": ["disk1"], "shfs": False}, {"scan_pace": "gentle"},
                                Path("/tmp/deedoop-thumbs"), cfg_dir, 2)
    assert [r["label"] for r in rows if not r["ok"]] == ["Where the index is"]
    rows = pace.array_checklist({"array": [], "shfs": False}, {}, cfg_dir / "thumbs", cfg_dir, 1)
    assert all(r["ok"] for r in rows)


def test_guide_and_hints_show_when_the_index_is_on_the_array(unraid, monkeypatch):
    with make_client(unraid) as client:
        assert "array-hint" not in client.get("/").text
        page = client.get("/guide/array").text
        assert "is not on an array disk right now" in page
        monkeypatch.setattr(pace, "index_on_array", lambda config_dir, mnt: True)
        monkeypatch.setattr(pace, "index_place", lambda config_dir, mnt, *a, **kw: {"array": ["disk2"], "shfs": True})
        assert 'href="/guide/array"' in client.get("/").text
        assert 'href="/guide/array"' in client.get("/setup").text
        page = client.get("/guide/array").text
        assert "deedoop's index is on <strong>disk2</strong>" in page
        assert "/mnt/disk2/appdata/deedoop" in page and page.count('class="pill warn"') == 2  # index, shfs
