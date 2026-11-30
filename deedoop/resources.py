"""The small resource monitor in the header: CPU, memory and disk I/O.

Everything here comes from /sys/fs/cgroup and /proc, which the kernel answers
from memory: no subprocess, no file on /mnt, and never the SQLite index, so it
stays quick while a scan keeps the array and the index busy.

Two views:

- **deedoop** (this container): its cgroup's CPU time, memory and the bytes it
  read and wrote. cgroup v2 (``cpu.stat``, ``memory.current``, ``io.stat``) and
  v1 (``cpuacct``, ``memory``, ``blkio``) are both read. Where the cgroup has no
  I/O counters, the processes' own ``/proc/<pid>/io`` are added up instead.
- **The server**: ``/proc/stat``, ``/proc/meminfo`` and ``/proc/diskstats``,
  which a container sees for the whole machine. On Unraid, ``/proc/mdstat``
  names the drives (parity, disk 1, ...), so the busy disks read as in Unraid.

Rates need two samples. A reading is taken at most once a second, however many
browsers ask, and is the change since the previous one. After a quiet spell (no
page open) a short second sample is taken, so a first reading is never an
average over the last hour.
"""

from __future__ import annotations

import os
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

MIN_GAP = 1.0       # seconds: a new sample at most this often, however many pages poll
STALE = 15.0        # seconds: an older previous sample is too old to measure a rate against
SETTLE = 0.4        # seconds between the two samples of a first reading
MAX_DISKS = 8       # busy disks listed in the details

# Whole drives only: partitions would count the same bytes twice. Unraid's array
# devices are md1 (older) or md1p1 (6.12 and later).
_DISK = re.compile(r"^(?:sd[a-z]+|hd[a-z]+|vd[a-z]+|xvd[a-z]+|nvme\d+n\d+|mmcblk\d+|md\d+(?:p\d+)?)$")
_NO_LIMIT = 1 << 60  # cgroup v1 writes "no limit" as a huge number


@dataclass
class Sample:
    t: float
    cpu_usec: int | None = None           # this container's CPU time
    io: tuple[int, int] | None = None     # this container's bytes read, written
    host_cpu: tuple[int, int] | None = None   # busy, total jiffies for the machine
    disks: dict[str, tuple[int, int, int]] = field(default_factory=dict)  # bytes read, written, busy ms


def _read(path: Path) -> str | None:
    try:
        return path.read_text()
    except (OSError, ValueError):
        return None


def _int(text: str | None) -> int | None:
    try:
        return int(text.strip()) if text is not None else None
    except ValueError:
        return None


def _kv(text: str | None) -> dict[str, int]:
    out: dict[str, int] = {}
    for line in (text or "").splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1].lstrip("-").isdigit():
            out[parts[0]] = int(parts[1])
    return out


class Monitor:
    """Reads and remembers samples. Safe to share between request threads."""

    def __init__(self, cgroup: str | Path = "/sys/fs/cgroup", proc: str | Path = "/proc",
                 clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep,
                 cpus: int | None = None):
        self.cg, self.proc = Path(cgroup), Path(proc)
        self.v2 = (self.cg / "cgroup.controllers").exists()
        self.clock, self.sleep = clock, sleep
        self.cpus = cpus or _cpu_count()
        self._lock = threading.Lock()
        self._prev: Sample | None = None
        self._last: dict | None = None
        self._last_at = 0.0

    # -- the reading the page shows ---------------------------------------------

    def reading(self) -> dict:
        with self._lock:
            now = self.clock()
            if self._last is not None and now - self._last_at < MIN_GAP:
                return self._last
            if self._prev is None or now - self._prev.t > STALE:
                self._prev = self.sample()
                self.sleep(SETTLE)
            cur = self.sample()
            self._last = self._compare(self._prev, cur)
            self._prev, self._last_at = cur, cur.t
            return self._last

    def recent(self, max_age: float = 10.0) -> dict | None:
        """The last reading if it is still fresh, for the first paint of a page
        (no sampling here, so a page never waits for it)."""
        if self._last is not None and self.clock() - self._last_at < max_age:
            return self._last
        return None

    def sample(self) -> Sample:
        return Sample(t=self.clock(), cpu_usec=self._cpu_usec(), io=self._io(),
                      host_cpu=self._host_cpu(), disks=self._diskstats())

    def _compare(self, a: Sample, b: Sample) -> dict:
        dt = max(b.t - a.t, 1e-3)
        limit_cpus = self._cpu_limit()
        app_cpus = limit_cpus or self.cpus
        mem_used, mem_limit = self._memory()
        host_total, host_avail = self._meminfo()
        if mem_limit is None or (host_total and mem_limit >= host_total):
            mem_limit = host_total  # no limit of its own: the server's memory is the ceiling

        app: dict = {"cpus": app_cpus, "cpu_limited": limit_cpus is not None,
                     "mem_used": mem_used, "mem_limit": mem_limit}
        if a.cpu_usec is not None and b.cpu_usec is not None:
            cores = max(b.cpu_usec - a.cpu_usec, 0) / 1e6 / dt
            app["cpu_cores"] = cores
            app["cpu_pct"] = _pct(cores, app_cpus)
        app["mem_pct"] = _pct(mem_used, mem_limit)
        if a.io is not None and b.io is not None:
            app["read_bps"] = max(b.io[0] - a.io[0], 0) / dt
            app["write_bps"] = max(b.io[1] - a.io[1], 0) / dt

        host: dict = {"cpus": self.cpus, "mem_total": host_total}
        if a.host_cpu and b.host_cpu and b.host_cpu[1] > a.host_cpu[1]:
            host["cpu_pct"] = _pct(b.host_cpu[0] - a.host_cpu[0], b.host_cpu[1] - a.host_cpu[1])
        if host_total and host_avail is not None:
            host["mem_used"] = host_total - host_avail
            host["mem_pct"] = _pct(host_total - host_avail, host_total)

        names, array_known = self._disk_names(b.disks)
        active, idle = [], 0
        for name, (r1, w1, t1) in b.disks.items():
            # With Unraid's drive list, each physical drive is shown (parity too);
            # its md device would count the same reads twice.
            if name not in a.disks or (array_known and name.startswith("md")):
                continue
            r0, w0, t0 = a.disks[name]
            d = {"name": name, "label": names.get(name, name),
                 "read_bps": max(r1 - r0, 0) / dt, "write_bps": max(w1 - w0, 0) / dt,
                 "busy_pct": min(_pct(max(t1 - t0, 0), dt * 1000) or 0, 100.0)}
            if d["read_bps"] or d["write_bps"] or d["busy_pct"] >= 0.5:
                active.append(d)
            else:
                idle += 1
        active.sort(key=lambda d: (d["busy_pct"], d["read_bps"] + d["write_bps"]), reverse=True)
        if b.disks:
            host["read_bps"] = sum(d["read_bps"] for d in active)
            host["write_bps"] = sum(d["write_bps"] for d in active)
        busiest = active[0] if active and active[0]["busy_pct"] else None
        return {"window": dt, "app": app, "host": host, "disks": active[:MAX_DISKS],
                "more_disks": max(len(active) - MAX_DISKS, 0), "idle_disks": idle, "busiest": busiest,
                "disk_count": len(b.disks) - (sum(n.startswith("md") for n in b.disks) if array_known else 0)}

    # -- this container (cgroup) -------------------------------------------------

    def _cpu_usec(self) -> int | None:
        if self.v2:
            return _kv(_read(self.cg / "cpu.stat")).get("usage_usec")
        ns = _int(_read(self.cg / "cpuacct" / "cpuacct.usage"))
        return ns // 1000 if ns is not None else None

    def _cpu_limit(self) -> float | None:
        if self.v2:
            parts = (_read(self.cg / "cpu.max") or "").split()
            if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit() and int(parts[1]):
                return int(parts[0]) / int(parts[1])
            return None
        quota = _int(_read(self.cg / "cpu" / "cpu.cfs_quota_us"))
        period = _int(_read(self.cg / "cpu" / "cpu.cfs_period_us"))
        if quota and quota > 0 and period:
            return quota / period
        return None

    def _memory(self) -> tuple[int | None, int | None]:
        """Memory in use without the page cache the kernel can drop at once
        (inactive files), as ``docker stats`` counts it; and the container's limit."""
        if self.v2:
            used = _int(_read(self.cg / "memory.current"))
            limit = _int(_read(self.cg / "memory.max"))  # "max" reads as None
            inactive = _kv(_read(self.cg / "memory.stat")).get("inactive_file", 0)
        else:
            used = _int(_read(self.cg / "memory" / "memory.usage_in_bytes"))
            limit = _int(_read(self.cg / "memory" / "memory.limit_in_bytes"))
            inactive = _kv(_read(self.cg / "memory" / "memory.stat")).get("total_inactive_file", 0)
            if limit is not None and limit >= _NO_LIMIT:
                limit = None
        if used is not None:
            used = max(used - inactive, 0)
        return used, limit

    def _io(self) -> tuple[int, int] | None:
        if self.v2:
            text = _read(self.cg / "io.stat")
            if text is not None:
                r = w = 0
                for line in text.splitlines():
                    for part in line.split()[1:]:
                        k, _, v = part.partition("=")
                        if k == "rbytes" and v.isdigit():
                            r += int(v)
                        elif k == "wbytes" and v.isdigit():
                            w += int(v)
                return r, w
        else:
            for name in ("blkio.throttle.io_service_bytes_recursive", "blkio.throttle.io_service_bytes"):
                text = _read(self.cg / "blkio" / name)
                if text and text.strip() and not text.startswith("Total"):
                    r = w = 0
                    for line in text.splitlines():
                        parts = line.split()
                        if len(parts) == 3 and parts[2].isdigit():
                            if parts[1] == "Read":
                                r += int(parts[2])
                            elif parts[1] == "Write":
                                w += int(parts[2])
                    return r, w
        return self._io_by_process()

    def _io_by_process(self) -> tuple[int, int] | None:
        """No cgroup I/O counters: add up the container's processes (a container
        sees only its own in /proc). A process that ends takes its bytes with it;
        the difference is clamped at zero."""
        r = w = 0
        seen = False
        try:
            entries = list(self.proc.iterdir())
        except OSError:
            return None
        for p in entries:
            if not p.name.isdigit():
                continue
            kv = dict(line.split(": ", 1) for line in (_read(p / "io") or "").splitlines() if ": " in line)
            if "read_bytes" in kv and "write_bytes" in kv:
                seen = True
                r += _int(kv["read_bytes"]) or 0
                w += _int(kv["write_bytes"]) or 0
        return (r, w) if seen else None

    # -- the whole server (/proc) --------------------------------------------------

    def _host_cpu(self) -> tuple[int, int] | None:
        line = (_read(self.proc / "stat") or "").split("\n", 1)[0].split()
        if len(line) < 5 or line[0] != "cpu":
            return None
        vals = [int(v) for v in line[1:9] if v.isdigit()]
        total = sum(vals)
        idle = vals[3] + (vals[4] if len(vals) > 4 else 0)  # idle + iowait
        return total - idle, total

    def _meminfo(self) -> tuple[int | None, int | None]:
        kv = {}
        for line in (_read(self.proc / "meminfo") or "").splitlines():
            k, _, rest = line.partition(":")
            parts = rest.split()
            if parts and parts[0].isdigit():
                kv[k] = int(parts[0]) * 1024
        return kv.get("MemTotal"), kv.get("MemAvailable")

    def _diskstats(self) -> dict[str, tuple[int, int, int]]:
        out = {}
        for line in (_read(self.proc / "diskstats") or "").splitlines():
            f = line.split()
            if len(f) < 13 or not _DISK.match(f[2]):
                continue
            try:
                out[f[2]] = (int(f[5]) * 512, int(f[9]) * 512, int(f[12]))
            except ValueError:
                continue
        return out

    def _disk_names(self, devices) -> tuple[dict[str, str], bool]:
        """Unraid's /proc/mdstat says which drive is parity and which is disk N
        (True: the array's drives are known). Elsewhere the md devices read as
        "disk N" and other drives keep the kernel's names."""
        text = _read(self.proc / "mdstat") or ""
        names: dict[str, str] = {}
        for m in re.finditer(r"^rdevName\.(\d+)=(\w+)$", text, re.M):
            slot, dev = int(m.group(1)), m.group(2)
            names[dev] = "parity" if slot == 0 else "parity 2" if slot == 29 else f"disk {slot}"
        if names:
            return names, True
        for dev in devices:
            m = re.match(r"^md(\d+)(?:p\d+)?$", dev)
            if m:
                names[dev] = f"disk {m.group(1)}"
        return names, False


def _pct(part: float | None, whole: float | None) -> float | None:
    if part is None or not whole:
        return None
    return max(0.0, min(100.0 * part / whole, 100.0))


def _cpu_count() -> int:
    try:
        return len(os.sched_getaffinity(0)) or 1
    except (AttributeError, OSError):
        return os.cpu_count() or 1
