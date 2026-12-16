"""Other apps stay responsive while deedoop scans (2026-12-06: "if I
interact with other docker applications like Jellyfin, how can we ensure they
stay responsive"): a gentle scan stops reading a disk while another program
reads it (the maintainer chose a full pause over a trickle),
runs ffmpeg with one thread, suggests a lower CPU share and drops every file it
read from the page cache."""

import os
import threading
from pathlib import Path

import pytest

from deedoop import av, db, hashing, pace
from deedoop.control import Stopped
from tests.conftest import write
from tests.test_pace import FakeClock
from tests.test_web import make_client


class Disk:
    """A drive another program may read at ``bps`` bytes a second (``play``);
    io_ticks stay unreadable so only stepping aside moves the rate."""

    def __init__(self, clock):
        self.clock, self.since, self.base, self.bps, self.extra = clock, clock(), 0, 0.0, 0

    def play(self, bps):
        self.base, self.since, self.bps = self.others() - self.extra, self.clock(), bps

    def others(self):
        return self.base + int((self.clock() - self.since) * self.bps) + self.extra


def gov(clock, disk, rate=100_000_000, **kw):
    return pace.Governor(lambda: None, 50, rate=rate, clock=clock, sleep=clock.sleep, others=disk.others, **kw)


def read_for(g, clock, seconds, chunk=1 << 20):
    end, got = clock() + seconds, 0
    while clock() < end:
        g.spend(chunk)
        got += chunk
    return got


def test_another_program_reading_the_disk_pauses_deedoop_there():
    clock = FakeClock()
    disk = Disk(clock)
    told, waits, read = [], [], []

    def film_ends_after_an_hour():                           # the job's checkpoint, called while deedoop waits
        waits.append(clock())
        if clock() - waits[0] >= 3600:
            disk.play(0)

    g = gov(clock, disk, on_aside=told.append, checkpoint=film_ends_after_an_hour)
    assert read_for(g, clock, 5) / 5 > 50e6                 # alone: the learned rate
    disk.play(4e6)                                           # Jellyfin starts a film from this disk
    start = clock()
    while not waits:                                         # deedoop notices within about a second
        g.spend(1 << 20)
        read.append(clock())
    assert len(told) == 1 and told[0] >= pace.OTHERS_BPS and waits[0] - start <= 1.5
    # that last spend waited, reading nothing, until the film was over and the disk quiet
    assert read[-1] - waits[0] >= 3600 + pace.ASIDE_SECONDS - 1
    assert len(told) == 1                                    # one step aside, not one per second
    assert g.rate == 100_000_000 and not g.aside             # the learned rate is kept
    assert read_for(g, clock, 5) / 5 > 50e6


def test_stop_and_pause_still_work_while_a_disk_waits():
    clock = FakeClock()
    disk = Disk(clock)
    calls = []

    def checkpoint():
        calls.append(clock())
        if len(calls) > 30:
            raise Stopped("stopped")

    g = gov(clock, disk, checkpoint=checkpoint)
    disk.play(4e6)                                           # a film that never ends
    with pytest.raises(Stopped):
        read_for(g, clock, 3600)
    assert len(calls) == 31 and calls[-1] - calls[0] <= 40   # about once a second


def test_a_trickle_from_others_does_not_count():
    clock = FakeClock()
    disk = Disk(clock)
    g = gov(clock, disk)
    disk.play(pace.OTHERS_BPS / 4)                     # a database touching a page now and then
    read_for(g, clock, 20)
    assert not g.aside


def test_deedoops_own_exiftool_or_ffmpeg_is_not_another_program():
    clock = FakeClock()
    disk = Disk(clock)
    g = gov(clock, disk)
    pace._local.bucket = g
    try:
        g.spend(1 << 20)
        with pace.helper():
            clock.now += 5                                   # ffmpeg reads 50 MB of this disk
            disk.extra += 50_000_000
            g.spend(1 << 20)
        clock.now += 1.5
        g.spend(1 << 20)                                     # the look that saw ffmpeg's reads is not judged
        clock.now += 1.5
        g.spend(1 << 20)
    finally:
        pace._local.bucket = None
    assert not g.aside and g.helpers == 0


def test_without_the_kernels_counters_nothing_changes():
    clock = FakeClock()
    g = pace.Governor(lambda: None, 50, rate=40_000_000, clock=clock, sleep=clock.sleep, others=lambda: None)
    read_for(g, clock, 10)
    assert not g.aside and g.other_bps is None


# -- the kernel's counters ----------------------------------------------------------------


def test_drive_reads_counts_sectors_read(tmp_path):
    (tmp_path / "diskstats").write_text(
        "   8      16 sdb 100 0 800 50 10 0 80 5 0 1234 55 0 0 0 0\n"
        "   8      32 sdc 100 0 200 50 10 0 80 5 0 999 55 0 0 0 0\n")
    assert pace.drive_reads(["sdb"], tmp_path) == 800 * 512
    assert pace.drive_reads(["sdb", "sdc"], tmp_path) == 1000 * 512
    assert pace.drive_reads(["sdz"], tmp_path) is None


def _io(path, read_bytes):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"rchar: 1\nwchar: 2\nsyscr: 3\nsyscw: 4\nread_bytes: {read_bytes}\nwrite_bytes: 0\n"
                    "cancelled_write_bytes: 0\n")


def test_own_reads_leaves_out_what_the_other_disk_threads_read(tmp_path):
    _io(tmp_path / "self" / "io", 10_000)
    _io(tmp_path / "self" / "task" / "4242" / "io", 7_000)   # disk2's thread
    assert pace.own_reads(tmp_path) == 10_000
    with pace._disk_threads_lock:
        pace._disk_threads.add(4242)
    try:
        assert pace.own_reads(tmp_path) == 3_000
    finally:
        with pace._disk_threads_lock:
            pace._disk_threads.discard(4242)
    assert pace.own_reads(tmp_path / "nope") is None


def test_this_kernel_counts_a_threads_reads():
    """On Linux with task I/O accounting (Unraid has it) the counter is there."""
    if not Path("/proc/self/io").exists():
        pytest.skip("no per-task I/O accounting here")
    assert isinstance(pace.own_reads(), int)


def test_for_disk_steps_aside_only_when_asked(tmp_path, monkeypatch):
    monkeypatch.setattr(pace, "drives_of", lambda *a, **k: ["sdb"])
    with pace.for_disk({}, tmp_path) as g:
        assert isinstance(g, pace.Governor) and g.others is not None
        assert threading.get_native_id() in pace._disk_threads
    assert threading.get_native_id() not in pace._disk_threads
    with pace.for_disk({"step_aside": False}, tmp_path) as g:
        assert isinstance(g, pace.Governor) and g.others is None
    assert pace.step_aside({}) and not pace.step_aside({"scan_pace": "full"})
    assert not pace.step_aside({"gentle_limit": "mbps"})
    assert "left alone" in pace.describe({}) and "left alone" not in pace.describe({"step_aside": False})


def test_seldom_logs_at_most_every_ten_minutes():
    clock = FakeClock()
    said = []
    f = pace.seldom(said.append, clock=clock)
    f(1.0)
    clock.now += 60
    f(2.0)
    clock.now += pace.ASIDE_LOG_SECONDS
    f(3.0)
    assert said == [1.0, 3.0]


# -- the CPU ------------------------------------------------------------------------------


def test_gentle_ffmpeg_decodes_with_one_thread(monkeypatch):
    seen = []
    monkeypatch.setattr(av, "_run", lambda args, timeout: seen.append(args) or b"\0" * (av.FRAME * av.FRAME))
    try:
        pace.set_cpu_pace("gentle")
        av.video_frame("/mnt/disk1/a.mkv", 1.0)
        pace.set_cpu_pace("full")
        av.video_frame("/mnt/disk1/a.mkv", 1.0)
    finally:
        pace.set_cpu_pace("full")
    gentle, full = seen
    assert gentle.index("-threads") < gentle.index("-i") and gentle[gentle.index("-threads") + 1] == "1"
    assert "-filter_threads" in gentle and "-threads" not in full


def test_setup_suggests_a_lower_cpu_share_only_while_it_is_the_default(tmp_path):
    (tmp_path / "cpu.weight").write_text("100\n")             # cgroup v2, Docker's default
    assert "--cpu-shares=256" in pace.cpu_share_note(tmp_path)
    (tmp_path / "cpu.weight").write_text("10\n")              # --cpu-shares=256
    assert pace.cpu_share_note(tmp_path) is None
    v1 = tmp_path / "v1"
    (v1 / "cpu").mkdir(parents=True)
    (v1 / "cpu" / "cpu.shares").write_text("1024\n")
    assert pace.cpu_share_note(v1)
    (v1 / "cpu" / "cpu.shares").write_text("256\n")
    assert pace.cpu_share_note(v1) is None
    assert pace.cpu_share_note(tmp_path / "nothing") is None


# -- the page cache -----------------------------------------------------------------------


def test_every_file_read_is_dropped_from_the_page_cache(tmp_path, monkeypatch):
    dropped = []
    real = os.posix_fadvise

    def spy(fd, offset, length, advice):
        if advice == os.POSIX_FADV_DONTNEED:
            dropped.append(fd)
        return real(fd, offset, length, advice)

    monkeypatch.setattr(os, "posix_fadvise", spy)
    small = write(tmp_path / "photo.jpg", os.urandom(4096))   # a small photo: read whole by the partial hash
    exp = hashing.Expected(small.stat().st_size, small.stat().st_mtime_ns)
    hashing.partial_hash(str(small), exp)
    hashing.full_hash(str(small), exp)
    assert len(dropped) == 2


# -- Setup --------------------------------------------------------------------------------


def test_setup_shows_and_saves_step_aside(unraid):
    assert db.DEFAULT_SETTINGS["step_aside"] is True
    with make_client(unraid) as client:
        page = client.get("/setup").text
        assert 'name="step_aside" value="1" checked' in page
        form = {"disk_mode": "single", "schedule_start": "01:00", "schedule_end": "07:00", "min_size": "1",
                "gentle_limit": "busy"}
        client.post("/setup/settings", data=form)
        c = db.connect(unraid.db_path)
        assert db.get_settings(c)["step_aside"] is False
        client.post("/setup/settings", data={**form, "step_aside": "1"})
        assert db.get_settings(c)["step_aside"] is True
        c.close()
