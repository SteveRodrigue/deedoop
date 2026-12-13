"""Archives "would literally take weeks, months" (Steve, 2026-12-13): a gentle
scan paused far more than it should. Unraid's own parity reads, deedoop's web
pages and deedoop's own reads counted a second late all looked like "another
program reading this disk", each one a 15 s pause; and a drive kept busy by
others pushed the allowed rate to the 1 MB/s floor even while deedoop was not
reading. Each disk now also says in the scan log where its time went."""

import os

from deedoop import pace
from tests.test_pace import FakeClock
from tests.test_step_aside import Disk, _io, gov, read_for


def _looks(clock, values, told=None):
    """A governor whose drive-minus-deedoop counter takes ``values``, one a second."""
    seq = iter(values)
    g = pace.Governor(lambda: None, 50, rate=40_000_000, clock=clock, sleep=clock.sleep,
                      others=lambda: next(seq, values[-1]), on_aside=told.append if told is not None else None)
    for _ in values[1:]:
        clock.now += 1.0
        g.spend(0)
    return g


def test_deedoops_own_reads_counted_late_are_not_another_program():
    """The thread's counter grows when a read is asked for, the drive's when it
    is done: at a look deedoop is 20 MB ahead, a second later the drive caught
    up. Before, that second looked like another program reading 20 MB/s."""
    clock = FakeClock()
    told = []
    g = _looks(clock, [0, -20_000_000, 0, -8_000_000, 0, 0], told)
    assert not told and not g.aside and g.other_bps == 0


def test_another_program_is_still_seen_when_deedoop_was_ahead():
    clock = FakeClock()
    told = []
    _looks(clock, [0, -20_000_000, 0, 4_000_000], told)  # caught up, then Jellyfin reads 4 MB in a second
    assert told == [4_000_000]


def test_unraid_parity_reads_for_a_write_are_not_another_program(tmp_path, monkeypatch):
    """Read/modify/write: Unraid reads the old block before it writes the new
    one, so a container writing 5 MB/s to the disk makes the drive read 5 MB/s."""
    monkeypatch.setattr(pace, "drives_of", lambda *a, **k: ["sdb"])
    stats = {"read": 0, "written": 0}

    def diskstats():
        (tmp_path / "diskstats").write_text(
            f"   8      16 sdb 100 0 {stats['read'] // 512} 50 10 0 {stats['written'] // 512} 5 0 1234 55 0 0 0 0\n")
    _io(tmp_path / "self" / "io", 0)
    diskstats()
    with pace.for_disk({}, tmp_path, proc=tmp_path) as g:
        before = g.others()
        stats["read"] += 5_120_000
        stats["written"] += 5_120_000                    # Plex's database, on the same disk
        diskstats()
        assert g.others() - before == 0
        stats["read"] += 4_096_000                       # a film
        diskstats()
        assert g.others() - before == 4_096_000


def test_the_web_pages_reading_the_index_are_deedoop_too(tmp_path):
    _io(tmp_path / "self" / "io", 10_000)
    _io(tmp_path / str(os.getppid()) / "io", 2_500)       # the web process that started the job
    assert pace.own_reads(tmp_path) == 12_500
    assert pace.drive_io(["sdz"], tmp_path) is None


def test_a_drive_kept_busy_by_others_does_not_drain_an_unused_rate():
    clock = FakeClock()
    ticks = {"sdb": 0}

    def busy_ms():                                       # others keep the drive 80% busy
        ticks["sdb"] = int((clock() - 1000) * 800)
        return dict(ticks)
    g = pace.Governor(busy_ms, 50, rate=40_000_000, clock=clock, sleep=clock.sleep)
    for _ in range(60):                                  # deedoop hashes photos: a little read now and then
        clock.now += 1.0
        g.spend(100_000)
    assert g.rate == 40_000_000
    read_for(g, clock, 10)                               # deedoop reads flat out into the busy drive
    assert g.rate < 40_000_000                           # now it does slow down


def test_each_disk_says_where_its_time_went(monkeypatch):
    clock = FakeClock()
    disk = Disk(clock)
    lines = []

    def film_for_five_minutes():
        if clock() - start >= 300:
            disk.play(0)
    g = gov(clock, disk, rate=10_000_000, on_report=lines.append, checkpoint=film_for_five_minutes)
    start = clock()
    disk.play(4e6)
    read_for(g, clock, pace.REPORT_SECONDS + 5)
    assert len(lines) == 1
    w = lines[0]
    assert 290 <= w["aside"] <= 330 and w["read"] > 0 and w["others"] >= 4e6 * 290
    text = pace.describe_window(w)
    assert text.startswith("last 10 min: read ") and "for other programs reading this disk" in text
    assert "worked" in text


def test_a_quiet_film_is_still_seen_while_deedoop_reads_at_its_usual_rate():
    clock = FakeClock()
    disk = Disk(clock)
    told = []
    g = gov(clock, disk, rate=40_000_000, on_aside=told.append, checkpoint=lambda: disk.play(0))
    read_for(g, clock, 3)
    disk.play(1_000_000)                                  # a 8 Mbit/s film
    read_for(g, clock, 3)
    assert told and told[0] >= 1_000_000 - pace.OWN_SLACK * 40_000_000 - 1_000
