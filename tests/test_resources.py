"""The header's resource monitor (resources.py): numbers from a fake cgroup and
/proc, and the poll that must never wait on the index."""

from pathlib import Path

from deedoop import db, resources
from deedoop.resources import Monitor
from tests.test_web import make_client

GB = 1 << 30


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


def put(root: Path, rel: str, text: str):
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)


def proc_tree(root: Path, busy=0, total=0, sda=(0, 0, 0), md=(0, 0, 0), mdstat=""):
    put(root, "stat", f"cpu  {busy} 0 0 {total - busy} 0 0 0 0 0 0\ncpu0 1 2 3 4\n")
    put(root, "meminfo", f"MemTotal:       {16 * GB // 1024} kB\nMemFree: 1 kB\nMemAvailable:   {12 * GB // 1024} kB\n")
    r, w, t = sda
    mr, mw, mt = md
    put(root, "diskstats",
        f"   7       0 loop0 9 0 999 0 0 0 0 0 0 0 0\n"
        f"   8       0 sda 1 0 {r // 512} 0 1 0 {w // 512} 0 0 {t} 0\n"
        f"   8       1 sda1 1 0 {r // 512} 0 1 0 {w // 512} 0 0 {t} 0\n"
        f"   8      16 sdb 0 0 0 0 0 0 0 0 0 0 0\n"
        f"   9       1 md1p1 1 0 {mr // 512} 0 1 0 {mw // 512} 0 0 {mt} 0\n")
    if mdstat:
        put(root, "mdstat", mdstat)


def v2_tree(root: Path, usec=0, rbytes=0, wbytes=0, mem=2 * GB, cpu_max="max 100000", mem_max="max"):
    put(root, "cgroup.controllers", "cpu io memory pids\n")
    put(root, "cpu.stat", f"usage_usec {usec}\nuser_usec 0\nsystem_usec 0\n")
    put(root, "cpu.max", cpu_max + "\n")
    put(root, "memory.current", f"{mem}\n")
    put(root, "memory.max", mem_max + "\n")
    put(root, "memory.stat", f"anon 1\ninactive_file {GB // 2}\n")
    put(root, "io.stat", f"8:0 rbytes={rbytes} wbytes={wbytes} rios=1 wios=1\n9:1 rbytes=0 wbytes=0\n")


def test_cgroup_v2_rates_memory_and_disks(tmp_path):
    cg, proc = tmp_path / "cg", tmp_path / "proc"
    clock = Clock()
    v2_tree(cg, usec=0, rbytes=0)
    proc_tree(proc, busy=0, total=0, sda=(0, 0, 0), md=(0, 0, 0))
    m = Monitor(cg, proc, clock=clock, sleep=clock.sleep, cpus=4)
    first = m.reading()  # two samples, SETTLE apart
    assert first["app"]["cpu_pct"] == 0
    clock.t += 2
    # Over 2 s: 3 CPU-seconds (1.5 of 4 CPUs), 200 MB read, sda busy 1 s of 2.
    v2_tree(cg, usec=3_000_000, rbytes=200 * 1024 * 1024, wbytes=4 * 1024 * 1024, cpu_max="200000 100000")
    proc_tree(proc, busy=50, total=200, sda=(100 * 1024 * 1024, 0, 1000), md=(100 * 1024 * 1024, 0, 1000))
    r = m.reading()
    app, host = r["app"], r["host"]
    assert abs(r["window"] - 2) < 1e-6
    assert app["cpu_limited"] and app["cpus"] == 2          # cpu.max 200000/100000
    assert abs(app["cpu_cores"] - 1.5) < 1e-6 and abs(app["cpu_pct"] - 75) < 1e-6
    assert app["mem_used"] == 2 * GB - GB // 2              # page cache it can drop is not "used"
    assert app["mem_limit"] == 16 * GB                      # no limit: the server's memory
    assert abs(app["read_bps"] - 100 * 1024 * 1024) < 1 and abs(app["write_bps"] - 2 * 1024 * 1024) < 1
    assert host["cpu_pct"] == 25 and host["mem_used"] == 4 * GB
    names = [d["name"] for d in r["disks"]]
    assert names == ["sda", "md1p1"]                        # no partitions, no loop devices, idle sdb left out
    assert r["disks"][0]["busy_pct"] == 50 and r["idle_disks"] == 1
    assert r["disks"][1]["label"] == "disk 1"               # no Unraid drive list: md1p1 reads as disk 1
    assert r["busiest"]["name"] == "sda"


def test_readings_are_shared_between_pages(tmp_path):
    """However many pages poll, a sample is taken at most once a second."""
    cg, proc = tmp_path / "cg", tmp_path / "proc"
    clock = Clock()
    v2_tree(cg)
    proc_tree(proc)
    m = Monitor(cg, proc, clock=clock, sleep=clock.sleep, cpus=4)
    calls = []
    real = m.sample
    m.sample = lambda: calls.append(1) or real()
    a = m.reading()
    assert len(calls) == 2  # a first reading takes two samples
    clock.t += 0.3
    assert m.reading() is a and len(calls) == 2
    clock.t += 1
    m.reading()
    assert len(calls) == 3
    assert m.recent() is not None
    clock.t += 60
    assert m.recent() is None  # stale: the page shows placeholders until the poll answers


def test_unraid_drive_names_and_no_double_count(tmp_path):
    cg, proc = tmp_path / "cg", tmp_path / "proc"
    clock = Clock()
    mdstat = "sbName=/boot/config/super.dat\nrdevName.0=sdb\ndiskName.1=md1p1\nrdevName.1=sda\n"
    v2_tree(cg)
    proc_tree(proc, mdstat=mdstat)
    m = Monitor(cg, proc, clock=clock, sleep=clock.sleep, cpus=4)
    m.reading()
    clock.t += 2
    proc_tree(proc, sda=(10 * 1024 * 1024, 0, 400), md=(10 * 1024 * 1024, 0, 400), mdstat=mdstat)
    r = m.reading()
    assert [(d["name"], d["label"]) for d in r["disks"]] == [("sda", "disk 1")]
    assert r["host"]["read_bps"] == 5 * 1024 * 1024  # the md device isn't added on top
    assert r["disk_count"] == 2                      # sda and sdb (parity)


def test_cgroup_v1(tmp_path):
    cg, proc = tmp_path / "cg", tmp_path / "proc"
    clock = Clock()

    def tree(ns, r, w):
        put(cg, "cpuacct/cpuacct.usage", f"{ns}\n")
        put(cg, "cpu/cpu.cfs_quota_us", "-1\n")
        put(cg, "cpu/cpu.cfs_period_us", "100000\n")
        put(cg, "memory/memory.usage_in_bytes", f"{GB}\n")
        put(cg, "memory/memory.limit_in_bytes", "9223372036854771712\n")
        put(cg, "memory/memory.stat", "total_inactive_file 0\n")
        put(cg, "blkio/blkio.throttle.io_service_bytes",
            f"8:0 Read {r}\n8:0 Write {w}\n8:0 Sync 0\n8:0 Total {r + w}\nTotal {r + w}\n")

    tree(0, 0, 0)
    proc_tree(proc)
    m = Monitor(cg, proc, clock=clock, sleep=clock.sleep, cpus=2)
    assert not m.v2
    m.reading()
    clock.t += 1
    tree(1_000_000_000, 3000, 1000)
    r = m.reading()["app"]
    assert r["cpu_pct"] == 50 and not r["cpu_limited"]
    assert r["mem_used"] == GB and r["mem_limit"] == 16 * GB
    assert r["read_bps"] == 3000 and r["write_bps"] == 1000


def test_missing_files_give_dashes_not_errors(tmp_path):
    """Outside a container, or with /proc hidden: blanks, never a failed page."""
    m = Monitor(tmp_path / "none", tmp_path / "none", cpus=1, sleep=lambda s: None)
    r = m.reading()
    assert r["disks"] == [] and r["app"].get("cpu_pct") is None and r["host"].get("cpu_pct") is None


def test_header_meters_and_poll(unraid, monkeypatch, tmp_path):
    cg, proc = tmp_path / "cg", tmp_path / "proc"
    v2_tree(cg)
    proc_tree(proc)
    with make_client(unraid) as client:
        client.app.state.monitor = Monitor(cg, proc, cpus=4, sleep=lambda s: None)
        page = client.get("/browse").text
        assert 'id="res"' in page and 'hx-get="/partials/resources"' in page
        # The poll never reads the index: the page context (job bar, notices) is not built for it.
        monkeypatch.setattr(db, "active_job", lambda c: (_ for _ in ()).throw(AssertionError("read the index")))
        r = client.get("/partials/resources")
        assert r.status_code == 200
        assert 'id="res-mini" hx-swap-oob="innerHTML"' in r.text and 'id="res-panel"' in r.text
        assert "CPU" in r.text and "Whole server" in r.text and "1.6 GB" in r.text


def test_signed_out_without_public_view_sees_no_numbers(unraid):
    """SC1: the poll sits behind the same guard as every page."""
    with make_client(unraid, signed_in=False) as client:
        r = client.get("/partials/resources", follow_redirects=False)
        assert r.status_code in (303, 401, 403) and "Whole server" not in r.text
        assert 'id="res"' not in client.get("/login").text


def test_module_uses_no_subprocess():
    src = Path(resources.__file__).read_text()
    assert "import subprocess" not in src and "import sqlite3" not in src and " db" not in src


def test_phone_menu_and_load_dots(unraid, tmp_path):
    """Phones: a burger button (aria-controls/aria-expanded) folds the nav, badge, account and
    theme into one menu; the monitor shows four dots whose fill carries the level."""
    import re
    cg, proc = tmp_path / "cg", tmp_path / "proc"
    v2_tree(cg)
    proc_tree(proc)
    with make_client(unraid) as client:
        client.app.state.monitor = Monitor(cg, proc, cpus=4, sleep=lambda s: None)
        page = client.get("/duplicates").text
        btn = re.search(r'<button[^>]*id="menu-btn"[^>]*>', page).group(0)
        assert 'aria-controls="menu"' in btn and 'aria-expanded="false"' in btn and "hidden" in btn
        menu = page[page.index('<div class="menu" id="menu">'):page.index("</header>")]
        assert '<nav aria-label="Main">' in menu and 'class="ro' in menu and 'class="theme"' in menu
        assert "Sign out" in menu
        assert "<script" not in page.split("</head>", 1)[1]  # behaviour stays in app.js (CSP)
        dots = re.search(r'<span class="res-dots" aria-hidden="true">(.*?)</span>\s*$', client.get(
            "/partials/resources").text.split('<div id="res-panel"')[0], re.S)
        assert dots and dots.group(1).count('class="dot') == 4
        assert "Server CPU" in page  # the fourth dot's reading, for screen readers
    with make_client(unraid, signed_in=False) as client:
        page = client.get("/login").text
        assert 'id="menu-btn"' in page and 'class="theme"' in page
