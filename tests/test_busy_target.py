"""Gentle scans keep each disk about N% busy: the read rate follows the
drive's busy time instead of a fixed 40 MB/s, and the benchmark proposes as many
disks as fit at that pace (Steve: "scanning all disks at 50% would be no worse
than 2 disks at full speed")."""

import os
import threading

from deedoop import benchmark, db, engine, hashing, pace
from tests.conftest import write
from tests.test_benchmark_proposal import add_bench
from tests.test_pace import FakeClock
from tests.test_web import make_client


class Drive:
    """A drive's io_ticks that grow by ``busy`` (0-1) of the time passed, plus
    what the reader's own reads add while it waits."""

    def __init__(self, clock, busy_per_byte=0.0, background=0.0):
        self.clock, self.per_byte, self.background = clock, busy_per_byte, background
        self.start = clock()
        self.read = 0

    def ticks(self):
        ms = (self.clock() - self.start) * 1000 * self.background + self.read * self.per_byte * 1000
        return {"sdb": int(ms)}


def run(gov, drive, clock, seconds, chunk=4 << 20):
    end = clock() + seconds
    got = 0
    while clock() < end:
        gov.spend(chunk)
        drive.read += chunk
        got += chunk
    return got


def test_rate_settles_where_the_drive_is_about_half_busy():
    clock = FakeClock()
    # 200 MB/s alone: each byte keeps the drive busy 1/200e6 s
    drive = Drive(clock, busy_per_byte=1 / 200e6)
    gov = pace.Governor(drive.ticks, 50, rate=40_000_000, clock=clock, sleep=clock.sleep)
    run(gov, drive, clock, 30)                      # ramp up from 40 MB/s
    got = run(gov, drive, clock, 20)
    assert 80e6 <= got / 20 <= 120e6                # about half of 200 MB/s, not 40
    assert 45 <= gov.busy <= 60


def test_rate_backs_off_when_another_program_keeps_the_drive_busy():
    clock = FakeClock()
    drive = Drive(clock, busy_per_byte=1 / 200e6)
    gov = pace.Governor(drive.ticks, 50, rate=100_000_000, clock=clock, sleep=clock.sleep)
    run(gov, drive, clock, 10)
    drive.background = 0.45                         # Plex starts reading the same drive
    run(gov, drive, clock, 20)
    assert gov.rate <= 25_000_000                   # deedoop keeps only what is left of the target
    drive.background = 0.0
    run(gov, drive, clock, 30)
    assert gov.rate >= 80_000_000                   # and comes back when it is quiet


def test_rate_does_not_climb_while_the_reader_is_not_held_back():
    """Hashing or decoding, not the bucket, holds the reader: a quiet drive
    must not push the rate up to a burst the drive cannot take later."""
    clock = FakeClock()
    drive = Drive(clock, busy_per_byte=1 / 200e6)
    gov = pace.Governor(drive.ticks, 50, rate=40_000_000, clock=clock, sleep=clock.sleep)
    for _ in range(20):
        gov.spend(1 << 20)
        drive.read += 1 << 20
        clock.now += 1.0                            # one MB a second, CPU-bound
    assert gov.rate == 40_000_000


def test_each_file_opened_costs_a_seek():
    clock = FakeClock()
    gov = pace.Governor(lambda: None, 50, rate=10_000_000, clock=clock, sleep=clock.sleep)
    for _ in range(100):
        gov.spend(4096, files=1)
    assert clock.slept >= (100 * (4096 + pace.FILE_COST)) / 10_000_000 - 1


def test_unreadable_busy_time_keeps_the_starting_rate():
    clock = FakeClock()
    gov = pace.Governor(lambda: None, 50, rate=40_000_000, clock=clock, sleep=clock.sleep)
    for _ in range(50):
        gov.spend(4 << 20)
    assert gov.rate == 40_000_000 and gov.busy is None


def test_readers_charge_one_file_per_file(tmp_path, monkeypatch):
    p = write(tmp_path / "big.bin", os.urandom(9 << 20))
    calls = []

    class Spy:
        def spend(self, n, files=0):
            calls.append(files)

    exp = hashing.Expected(p.stat().st_size, p.stat().st_mtime_ns)
    monkeypatch.setattr(pace._local, "bucket", Spy(), raising=False)
    hashing.partial_hash(str(p), exp)
    hashing.full_hash(str(p), exp)
    pace._local.bucket = None
    assert calls.count(1) == 2 and sum(calls) == 2


# -- settings -----------------------------------------------------------------------------


def test_busy_target_is_the_gentle_default_and_clamped():
    assert db.DEFAULT_SETTINGS["gentle_limit"] == "busy" and db.DEFAULT_SETTINGS["busy_target_pct"] == 50
    assert pace.busy_target({}) == 50
    assert pace.busy_target({"busy_target_pct": 99}) == pace.MAX_BUSY_PCT
    assert pace.busy_target({"busy_target_pct": 1}) == pace.MIN_BUSY_PCT
    assert pace.busy_target({"busy_target_pct": "x"}) == 50
    assert pace.busy_target({"gentle_limit": "mbps"}) == 0
    assert pace.busy_target({"scan_pace": "full"}) == 0
    assert "about 50% busy" in pace.describe({})
    assert "at most 40 MB/s" in pace.describe({"gentle_limit": "mbps", "read_limit_mbps": 40})


def test_setup_saves_the_gentle_limit(unraid):
    with make_client(unraid) as client:
        page = client.get("/setup").text
        assert 'name="gentle_limit" value="busy" checked' in page and 'name="busy_target_pct"' in page
        form = {"disk_mode": "single", "schedule_start": "01:00", "schedule_end": "07:00", "min_size": "1"}
        client.post("/setup/settings", data={**form, "gentle_limit": "busy", "busy_target_pct": "300"})
        c = db.connect(unraid.db_path)
        assert db.get_settings(c)["busy_target_pct"] == pace.MAX_BUSY_PCT
        client.post("/setup/settings", data={**form, "gentle_limit": "mbps", "read_limit_mbps": "60"})
        s = db.get_settings(c)
        assert (s["gentle_limit"], s["read_limit_mbps"]) == ("mbps", 60)
        r = client.post("/setup/settings", data={**form, "gentle_limit": "wild"}, follow_redirects=True)
        assert "Unknown gentle limit" in r.text and db.get_settings(c)["gentle_limit"] == "mbps"
        c.close()



def test_every_settings_card_has_its_own_save(unraid):
    """Disk mode used to say "saved with Save settings at the end of Schedule,
    below" (Steve, 2026-12-02): each card of the settings form saves on its own."""
    with make_client(unraid) as client:
        page = client.get("/setup").text
    start = page.index('action="/setup/settings"')
    form = page[start : page.index("</form>", start)]
    cards = form.split('<section class="card"')[1:]
    assert len(cards) >= 5
    for card in cards:
        assert "<button>Save settings</button>" in card, card[:80]
    assert "end of Schedule" not in page

# -- which drive a folder is on -----------------------------------------------------------


def _sys(tmp_path, chain):
    """A fake /sys/dev/block entry for tmp_path's device, pointing at ``chain``
    (a path under a fake /sys/devices built by the caller)."""
    st = os.stat(tmp_path)
    block = tmp_path / "sys" / "dev" / "block"
    block.mkdir(parents=True)
    (block / f"{os.major(st.st_dev)}:{os.minor(st.st_dev)}").symlink_to(chain)
    return block


def test_a_partition_is_read_as_its_drive(tmp_path):
    part = tmp_path / "devices" / "sdb" / "sdb1"
    part.mkdir(parents=True)
    (part / "partition").write_text("1")
    assert pace.drives_of(tmp_path, proc=tmp_path / "proc", sys_block=_sys(tmp_path, part)) == ["sdb"]


def test_an_unraid_array_disk_is_read_as_its_physical_drive(tmp_path):
    md = tmp_path / "devices" / "md1" / "md1p1"
    md.mkdir(parents=True)
    (md / "partition").write_text("1")
    proc = tmp_path / "proc"
    proc.mkdir()
    (proc / "mdstat").write_text("rdevName.0=sdc\ndiskName.1=md1p1\nrdevName.1=sdd\n")
    block = _sys(tmp_path, md)
    assert pace.drives_of(tmp_path, proc=proc, sys_block=block) == ["sdd"]
    (proc / "mdstat").write_text("")  # md's own counters say nothing: fall back to the fixed cap
    assert pace.drives_of(tmp_path, proc=proc, sys_block=block) == []


def test_an_encrypted_disk_is_read_as_the_drive_under_it(tmp_path):
    dev = tmp_path / "devices"
    (dev / "sde" / "sde1").mkdir(parents=True)
    (dev / "sde" / "sde1" / "partition").write_text("1")
    (dev / "dm-0" / "slaves").mkdir(parents=True)
    (dev / "dm-0" / "slaves" / "sde1").symlink_to(dev / "sde" / "sde1")
    assert pace.drives_of(tmp_path, proc=tmp_path / "proc", sys_block=_sys(tmp_path, dev / "dm-0")) == ["sde"]


def test_no_drive_for_a_folder_that_is_not_there(tmp_path):
    assert pace.drives_of(tmp_path / "nope") == []


def test_busy_ms_reads_io_ticks(tmp_path):
    (tmp_path / "diskstats").write_text(
        "   8      16 sdb 100 0 800 50 10 0 80 5 0 1234 55 0 0 0 0\n"
        "   8      32 sdc 100 0 800 50 10 0 80 5 0 999 55 0 0 0 0\n")
    assert pace.busy_ms(["sdb"], tmp_path) == {"sdb": 1234}
    assert pace.busy_ms(["sdb", "sdz"], tmp_path) is None


# -- the scan uses it ---------------------------------------------------------------------


def test_each_disk_job_keeps_its_drive_at_the_target(tmp_path, monkeypatch):
    from tests.test_queue import fake_scan

    seen = {}
    monkeypatch.setattr(pace, "drives_of", lambda folder, *a: ["sdb"] if "disk1" in str(folder) else [])
    monkeypatch.setattr(pace, "busy_ms", lambda devices, *a: {"sdb": 0})

    def fn(ctx, disk, phase, rows, settings):
        seen[disk] = getattr(pace._local, "bucket", None)

    scan, steps = fake_scan(tmp_path, ["disk1", "disk2"], ["walk"], fn,
                            {"scan_pace": "gentle", "gentle_limit": "busy", "busy_target_pct": 40,
                             "read_limit_mbps": 30})
    for d in ("disk1", "disk2"):
        scan.conn.execute("INSERT INTO roots(path, user_path, disk, enabled, source, created_at) VALUES (?, ?, ?, 1, 'share', 0)",
                          (f"/mnt/{d}/Photos", "/mnt/user/Photos", d))
    engine.run_queue(scan, steps)
    assert isinstance(seen["disk1"], pace.Governor) and seen["disk1"].target == 40
    assert type(seen["disk2"]) is pace.Bucket and seen["disk2"].rate == 30_000_000  # drive not found: fixed cap
    lines, _ = scan.ctx.status.log_since(0)
    text = " ".join(str(x) for x in lines)
    assert "disk1: kept about 40% busy" in text and "disk2: its drive's busy time cannot be read" in text
    assert threading.current_thread().name == "MainThread" and getattr(pace._local, "bucket", None) is None


# -- the benchmark proposal ---------------------------------------------------------------


def proposal(solo, capacity, fastest=2, hash_mbps=3000, cpus=8):
    return {"disk_mode": "parallel" if fastest > 1 else "single", "parallel_disks": max(fastest, 2),
            "fastest_disks": fastest, "hash_threads": 1, "solo_mbps": solo, "capacity_mbps": capacity,
            "hash_mbps": hash_mbps, "cpus": cpus}


def test_half_speed_fits_every_disk_when_the_controller_keeps_up():
    p = proposal([180, 180, 175, 170], 690, fastest=4)
    got = benchmark.for_pace(p, {"scan_pace": "gentle"})
    assert (got["disk_mode"], got["parallel_disks"]) == ("parallel", 4)
    assert got["shared"] == {"target": 50, "disks": 4, "fastest": 4}


def test_half_speed_fits_more_disks_than_full_speed_on_a_slow_controller():
    """The controller gives 2 disks' worth: full speed proposes 2, half speed 3."""
    p = proposal([180, 180, 180, 180], 360, fastest=2)
    assert benchmark.for_pace(p, {"scan_pace": "gentle"})["parallel_disks"] == 3
    assert benchmark.for_pace(p, {"scan_pace": "full"})["parallel_disks"] == 2
    assert benchmark.for_pace(p, {"scan_pace": "gentle", "busy_target_pct": 25})["parallel_disks"] == 4


def test_half_speed_can_turn_one_disk_at_a_time_into_parallel():
    p = proposal([180, 180], 190, fastest=1)       # two disks together were no faster
    got = benchmark.for_pace(p, {"scan_pace": "gentle"})
    assert got["disk_mode"] == "single"            # 2 x 90 > 80% of 190
    got = benchmark.for_pace(p, {"scan_pace": "gentle", "busy_target_pct": 30})
    assert (got["disk_mode"], got["parallel_disks"]) == ("parallel", 2)


def test_the_cpu_limits_the_half_speed_proposal():
    p = proposal([180] * 6, 1100, fastest=6, hash_mbps=300)
    assert benchmark.for_pace(p, {"scan_pace": "gentle"})["parallel_disks"] == 2   # 2 x 90 <= 240


def test_fixed_cap_and_old_results_keep_two_disks():
    p = proposal([180] * 4, 700, fastest=4)
    assert benchmark.for_pace(p, {"scan_pace": "gentle", "gentle_limit": "mbps"})["parallel_disks"] == 2
    old = {k: v for k, v in p.items() if k not in ("solo_mbps", "capacity_mbps")}
    assert benchmark.for_pace(old, {"scan_pace": "gentle"})["parallel_disks"] == 2


def test_benchmark_saves_what_the_gentle_proposal_needs(tmp_path):
    for d in ("d1", "d2"):
        write(tmp_path / d / "big.bin", os.urandom(5 << 20))
    cfg = benchmark.BenchConfig(seconds_per_test=0.2, bytes_per_test=5 << 20)
    r = benchmark.run_benchmark({"d1": [str(tmp_path / "d1")], "d2": [str(tmp_path / "d2")]}, cfg)
    p = r["proposal"]
    assert len(p["solo_mbps"]) == 2 and p["capacity_mbps"] >= max(p["solo_mbps"]) and p["hash_mbps"] > 0


def test_setup_explains_the_half_speed_proposal(unraid):
    add_bench(unraid.db_path, proposal([180, 175, 170, 165], 680, fastest=4))
    with make_client(unraid) as client:
        page = client.get("/setup").text
        assert "Gentle scans keep each disk about 50% busy" in page
        r = client.post("/setup/benchmark/apply", follow_redirects=True)
        assert "Disks read at once: 1 → 4" in r.text
        c = db.connect(unraid.db_path)
        s = db.get_settings(c)
        assert (s["disk_mode"], s["parallel_disks"]) == ("parallel", 4)
        c.close()
