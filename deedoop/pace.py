"""Sharing the server while a scan runs.

On Unraid the disks a scan reads are the disks Plex, the *arr apps and every
other container read too, and the index lives on the same cache pool as their
appdata. Reading four array disks flat out made other containers stall
(v0.11), so a scan can be **gentle** (the default) or run at **full speed**:

* I/O priority of the job's process. Gentle uses the *idle* class: the kernel
  serves deedoop's reads when no other program is waiting on that disk.
  Full speed uses the lowest *best-effort* level, still below other
  containers. Threads and the ExifTool and ffmpeg processes started later
  inherit it. How much it helps depends on the disk's I/O scheduler (BFQ
  honours it fully, mq-deadline since Linux 5.14), so it is not the only lever.
* A limit per disk (gentle only): each disk's reader thread spends from its
  own token bucket before every read, and before every file it opens. By
  default (``gentle_limit`` "busy") the bucket's rate follows how busy
  the disk is: the kernel's busy time for the drive (``/proc/diskstats``, the
  Busy % of the header's monitor) is read about once a second and the rate goes
  down while the drive is busier than ``busy_target_pct``, whoever keeps it
  busy (another container, a parity update, the index), and up while it is
  quieter and the bucket was what held the reader back. A fixed byte cap could
  not do this: 40 MB/s of films keeps a drive about a third busy, 40 MB/s of
  small photos can keep it busy all the time, because the heads mostly seek.
  Where the drive cannot be found (not Linux, an odd mount), or with
  ``gentle_limit`` "mbps", the rate is fixed at ``read_limit_mbps``. This
  holds whatever the scheduler does.
* Stepping aside (the busy target, ``step_aside`` on): the kernel counts the
  bytes read from each drive (``/proc/diskstats``) and the bytes each of
  deedoop's threads read (``/proc/self/task/N/io``). Whatever the drive read
  that deedoop did not is another program: Jellyfin playing a film, Plex
  loading posters, a parity update. While that is more than ``OTHERS_BPS``,
  deedoop does not read that drive at all (the maintainer chose a full pause over a
  trickle, 2026-12-06), until the drive has been free of other readers for
  ``ASIDE_SECONDS``; its other disks keep their pace. Stop and Pause still
  work while a disk waits.
  The busy target alone shared the drive's time half and half, and every
  seek deedoop made between a player's reads made the player wait. While
  deedoop's own ExifTool or ffmpeg reads (their reads are not the thread's),
  the drive is not judged. Three things are not another program (2026-12-13,
  a user: archives "would literally take weeks"): the reads Unraid makes to
  update parity when anyone writes to the drive (read/modify/write reads as
  much as it writes, so the drive's own writes are taken off), deedoop's web
  process reading the index, and deedoop's own reads that the kernel counted
  for the thread in one second and for the drive in the next (or a few
  percent more or less, ``OWN_SLACK``).
* Where the time goes: every ``REPORT_SECONDS`` each disk's reader writes one
  line to the scan log saying how much it read and how long it waited for
  other programs, for the busy target, and how long it worked
  (:func:`describe_window`).
* The CPU (gentle only): ffmpeg decodes with one thread. The job's process
  runs at a lower CPU priority, but Docker gives each container an equal
  share of the CPU whatever its processes' priority, so Setup suggests a lower
  ``--cpu-shares`` for the container (:func:`cpu_share_note`).
* Fewer, larger index commits (gentle only): new rows and hashes are written
  every ``GENTLE_FLUSH_SECONDS`` instead of every 2 seconds, so the cache pool
  sees fewer small writes.
"""

from __future__ import annotations

import contextlib
import ctypes
import functools
import logging
import os
import platform
import re
import sys
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path

from .control import fmt_bytes, fmt_seconds

log = logging.getLogger("deedoop.pace")

PACES = ("gentle", "full")
DEFAULT_LIMIT_MBPS = 40
MIN_LIMIT_MBPS, MAX_LIMIT_MBPS = 5, 2000
FULL_FLUSH_SECONDS = 2.0
GENTLE_FLUSH_SECONDS = 10.0
# The index on an array disk: every write there also reads and writes parity,
# so scan results wait in memory and are written about once a minute, and the
# write-ahead log is copied into the database about once a minute too (by the
# worker's regular WAL shrink) instead of every 4 MB. A crash loses at most a
# minute of reading; the scan reads those files again when it resumes.
ARRAY_FLUSH_SECONDS = 60.0
ARRAY_BATCH_ROWS = 50_000
ARRAY_AUTOCHECKPOINT_PAGES = 16_384  # 64 MB of 4 KB pages, the WAL size limit
# The benchmark proposes at most this many disks at once while a gentle scan
# shares the server with a fixed MB/s cap; full speed may use every disk the
# benchmark found worth it, and the busy target as many as fit half the
# controller's measured throughput (see benchmark.for_pace).
SHARED_MAX_DISKS = 2

# -- the busy target (gentle_limit "busy") ---------------------------------------------
GENTLE_LIMITS = ("busy", "mbps")
DEFAULT_BUSY_PCT = 50
MIN_BUSY_PCT, MAX_BUSY_PCT = 10, 90
BUSY_DEADBAND = 5          # percentage points either side of the target where the rate is left alone
GOVERN_SECONDS = 1.0       # how often the drive's busy time is read
START_RATE = DEFAULT_LIMIT_MBPS * 1_000_000
MIN_RATE = 1_000_000       # never slower than 1 MB/s: a scan always moves
MAX_RATE = MAX_LIMIT_MBPS * 1_000_000
STEP_DOWN, STEP_UP = 0.5, 1.25  # the most the rate changes in one second
# Opening a file costs one seek on a spinning disk, about as long as reading
# this many bytes. Charged per file, so a disk of small files slows down by
# files a second, not only by bytes.
FILE_COST = 256 * 1024

# -- stepping aside (the busy target with step_aside on) ---------------------------------
# Other programs reading more than this from a drive, in bytes a second, make
# deedoop step aside on it. Below it: a container's database touching a page,
# Unraid reading a disk's SMART data, rounding between the two counters.
OTHERS_BPS = 256 * 1024
# The two counters drift apart by a little of what deedoop itself reads
# (readahead, reads in flight at a look; up to 1 MB in a second at 100 MB/s on
# a real kernel once the one-look lag is taken off, 2026-12-13): that much is
# not another program. Small enough that a film read at 1 MB/s still shows
# while deedoop reads 40 MB/s.
OWN_SLACK = 0.01
ASIDE_SECONDS = 15.0       # how long the drive must be free of other readers before deedoop speeds up again
ASIDE_LOG_SECONDS = 600.0  # the scan log says so at most this often per disk
REPORT_SECONDS = 600.0     # each disk's "where the time went" line in the scan log

# ioprio_set(2): which, class and level.
IOPRIO_WHO_PROCESS = 1
IOPRIO_CLASS_BE, IOPRIO_CLASS_IDLE = 2, 3
IOPRIO_CLASS_SHIFT = 13
_SYS_IOPRIO_SET = {"x86_64": 251, "amd64": 251, "aarch64": 30, "arm64": 30, "i686": 289, "i386": 289,
                   "armv7l": 314, "armv6l": 314}


def pace_of(settings: dict) -> str:
    return settings.get("scan_pace") if settings.get("scan_pace") in PACES else "gentle"


def gentle_limit(settings: dict) -> str:
    return settings.get("gentle_limit") if settings.get("gentle_limit") in GENTLE_LIMITS else "busy"


def busy_target(settings: dict) -> int:
    """The busy percentage a gentle scan keeps each disk near (0: not used)."""
    if pace_of(settings) != "gentle" or gentle_limit(settings) != "busy":
        return 0
    try:
        pct = int(settings.get("busy_target_pct") or DEFAULT_BUSY_PCT)
    except (TypeError, ValueError):
        pct = DEFAULT_BUSY_PCT
    return max(MIN_BUSY_PCT, min(pct, MAX_BUSY_PCT))


def step_aside(settings: dict) -> bool:
    """Whether a gentle scan steps aside on a drive another program reads."""
    return bool(busy_target(settings)) and settings.get("step_aside", True) is not False


def limit_bytes(settings: dict) -> int:
    """Bytes per second one disk may be read at with a fixed cap, 0 for no
    cap. With the busy target this is the cap used where the drive's busy
    time cannot be read."""
    if pace_of(settings) != "gentle":
        return 0
    mbps = int(settings.get("read_limit_mbps") or DEFAULT_LIMIT_MBPS)
    return max(MIN_LIMIT_MBPS, min(mbps, MAX_LIMIT_MBPS)) * 1_000_000


def flush_seconds(settings: dict, on_array: bool = False) -> float:
    if on_array:
        return ARRAY_FLUSH_SECONDS
    return GENTLE_FLUSH_SECONDS if pace_of(settings) == "gentle" else FULL_FLUSH_SECONDS


def describe(settings: dict) -> str:
    """One line for the scan log."""
    if pace_of(settings) != "gentle":
        return "full speed"
    if busy_target(settings):
        aside = ", left alone while another program reads it" if step_aside(settings) else ""
        return (f"gentle: other programs' disk reads first, each disk kept about {busy_target(settings)}% busy{aside} "
                f"({limit_bytes(settings) // 1_000_000} MB/s per disk where that cannot be measured)")
    return f"gentle: other programs' disk reads first, at most {limit_bytes(settings) // 1_000_000} MB/s per disk"


# -- I/O priority ------------------------------------------------------------------------


def ioprio_value(pace: str) -> int:
    if pace == "gentle":
        return IOPRIO_CLASS_IDLE << IOPRIO_CLASS_SHIFT
    return (IOPRIO_CLASS_BE << IOPRIO_CLASS_SHIFT) | 7


def set_io_priority(pace: str) -> bool:
    """Lower the calling thread's I/O priority (threads and processes it starts
    later inherit it). Call it first thing in the job's process. Lowering a
    priority needs no privilege; True when the kernel took it."""
    nr = _SYS_IOPRIO_SET.get(platform.machine().lower())
    if nr is None or not sys.platform.startswith("linux"):  # not Linux, or an unknown CPU
        return False
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        ok = libc.syscall(nr, IOPRIO_WHO_PROCESS, 0, ioprio_value(pace)) == 0
    except (OSError, AttributeError):
        return False
    if not ok:
        log.warning("could not lower the scan's I/O priority (errno %s)", ctypes.get_errno())
    return ok


# -- read cap ----------------------------------------------------------------------------


class Bucket:
    """A token bucket: ``spend(n)`` sleeps just long enough that reads average
    ``rate`` bytes a second, allowing a burst of ``burst`` seconds' worth."""

    def __init__(self, rate: int, burst: float = 0.5, clock=time.monotonic, sleep=time.sleep):
        self.rate, self.burst, self.clock, self.sleep = rate, burst, clock, sleep
        self.t = clock() - burst

    def reserve(self, n: int, files: int = 0, rate: int | None = None) -> float:
        """Advance the bucket by ``n`` bytes and return seconds to wait."""
        now = self.clock()
        self.t = max(self.t, now - self.burst) + n / (rate or self.rate)
        return max(0.0, self.t - now)

    def spend(self, n: int, files: int = 0, rate: int | None = None) -> None:
        if (wait := self.reserve(n, files, rate)) > 0:
            self.sleep(wait)


class Governor(Bucket):
    """A bucket whose rate keeps the drive near ``target`` percent busy.

    ``busy_ms()`` returns each drive's busy time so far in milliseconds (the
    kernel's io_ticks), or None when it cannot be read; with several drives
    (an encrypted or LVM device) the busiest counts. About once a second the
    busy share since the last look is compared with the target: busier, and the
    rate drops in proportion (at most by half); quieter, and the rate rises (at
    most by a quarter), but only if the reader spent most of what the bucket
    allowed, so time spent hashing or decoding never inflates it. Within
    ``BUSY_DEADBAND`` points of the target nothing changes.

    ``others()``, when given, returns the bytes other programs have read from
    the drive so far (the drive's reads less deedoop's), or None when that
    cannot be told. More than ``OTHERS_BPS`` in a look and the reader steps
    aside: ``spend`` waits, reading nothing, until ``ASIDE_SECONDS`` pass
    without other readers, calling ``checkpoint()`` (the job's pause and stop)
    about once a second. The learned rate is kept for when it ends.
    ``on_aside(bps)`` is called when a step aside begins; ``on_report(window)``
    every ``REPORT_SECONDS`` with where the time went (:func:`describe_window`)."""

    def __init__(self, busy_ms: Callable[[], dict[str, int] | None], target: int, rate: int = START_RATE,
                 file_cost: int = FILE_COST, clock=time.monotonic, sleep=time.sleep,
                 others: Callable[[], int | None] | None = None,
                 on_aside: Callable[[float], None] | None = None,
                 checkpoint: Callable[[], None] | None = None,
                 on_report: Callable[[dict], None] | None = None):
        super().__init__(rate, clock=clock, sleep=sleep)
        self.busy_ms, self.target, self.file_cost = busy_ms, target, file_cost
        self.others, self.on_aside, self.checkpoint = others, on_aside, checkpoint
        self.spent = 0
        self.since = clock()
        self.ticks = busy_ms()
        self.seen = others() if others else None
        self.helpers = 0            # deedoop's own ExifTool or ffmpeg reading for this thread right now
        self.helper_seen = False    # ... at any time since the last look
        self.aside_until = 0.0
        self.busy: float | None = None  # the last busy share seen, for the status line
        self.other_bps: float | None = None  # what other programs read in the last look, bytes a second
        # The kernel counts a read for the thread when it is asked for and for the
        # drive when it is done: a read asked for just before a look shows on the
        # drive in the next one. What deedoop was ahead by in the last look is
        # taken off the next, so its own reads are never another program.
        self.ahead = 0
        self.asked = 0              # bytes this thread read since the last look
        self.on_report = on_report
        self.window = _Window(clock())

    @property
    def aside(self) -> bool:
        return self.clock() < self.aside_until

    def spend(self, n: int, files: int = 0) -> None:
        self._adjust()
        w = self.window
        if self.aside:
            began = self.clock()
            while self.aside:  # another program is reading this drive: wait for it to finish
                if self.checkpoint:
                    self.checkpoint()
                self.sleep(max(0.01, min(GOVERN_SECONDS, self.aside_until - self.clock())))
                self._adjust()
            w.aside += self.clock() - began
        cost = n + files * self.file_cost
        self.spent += cost
        began = self.clock()
        super().spend(cost)
        w.held += self.clock() - began
        w.read += n
        w.files += files
        self.asked += n

    def _report(self, now: float) -> None:
        w = self.window
        if now - w.start < REPORT_SECONDS:
            return
        if self.on_report:
            self.on_report(w.as_dict(now, self.rate))
        self.window = _Window(now)

    def _adjust(self) -> None:
        now = self.clock()
        window = now - self.since
        if window < GOVERN_SECONDS:
            return
        ticks = self.busy_ms()
        seen = self.others() if self.others else None
        if seen is not None and self.seen is not None and not self.helper_seen and not self.helpers:
            moved = seen - self.seen - self.ahead - OWN_SLACK * self.asked
            self.ahead = max(0, self.seen - seen)
            self.other_bps = max(0, moved) / window
            self.window.others += max(0, int(moved))
            if self.other_bps >= OTHERS_BPS:
                if now >= self.aside_until and self.on_aside:
                    self.on_aside(self.other_bps)
                self.aside_until = now + ASIDE_SECONDS
        else:
            self.ahead = 0
        if ticks and self.ticks and ticks.keys() == self.ticks.keys() \
                and all(ticks[d] >= self.ticks[d] for d in ticks):
            busy = min(100.0, 100.0 * max(ticks[d] - self.ticks[d] for d in ticks) / (window * 1000))
            used = self.spent / (window * self.rate)
            self.busy = busy
            self.window.busy_sum += busy * window
            self.window.busy_time += window
            if now < self.aside_until:
                factor = 1.0  # the reader waits for the other program: keep what was learned
            elif busy > self.target + BUSY_DEADBAND and used >= 0.5:
                # only while deedoop reads what it may: lowering a rate it does not
                # use (it is hashing, or another program keeps the drive busy) only
                # leaves it at the floor, 1 MB/s, when it reads again
                factor = max(STEP_DOWN, self.target / busy)
            elif busy < self.target - BUSY_DEADBAND and used >= 0.8:
                factor = min(STEP_UP, self.target / max(busy, 1.0))
            else:
                factor = 1.0
            self.rate = int(max(MIN_RATE, min(self.rate * factor, MAX_RATE)))
        self.ticks, self.since, self.spent, self.seen, self.asked = ticks, now, 0, seen, 0
        self.helper_seen = self.helpers > 0
        self._report(now)


class _Window:
    """Where one disk's reader spent its time since ``start`` (for the scan log)."""

    def __init__(self, start: float):
        self.start, self.aside, self.held, self.read, self.files = start, 0.0, 0.0, 0, 0
        self.busy_sum = self.busy_time = self.others = 0.0

    def as_dict(self, now: float, rate: int) -> dict:
        return {"seconds": now - self.start, "aside": self.aside, "held": self.held, "read": self.read,
                "files": self.files, "busy": self.busy_sum / self.busy_time if self.busy_time else None,
                "others": self.others, "rate": rate}


def describe_window(w: dict) -> str:
    """One scan-log line: 'last 10 min: read 1.2 GB (2.0 MB/s); waited 8 min (87%) for other
    programs reading this disk (310.0 MB read by them); 50 s (8%) for the busy target (drive 63%
    busy, allowed 1.0 MB/s); worked 30 s (5%) (reading, hashing, saving)'."""
    total = max(w["seconds"], 1e-9)
    worked = max(0.0, total - w["aside"] - w["held"])

    def part(s: float) -> str:
        return f"{fmt_seconds(s)} ({100 * s / total:.0f}%)"
    bits = [f"last {fmt_seconds(total)}: read {fmt_bytes(w['read'])} ({fmt_bytes(int(w['read'] / total))}/s)"]
    waits = []
    if w["aside"] >= 1:
        waits.append(f"waited {part(w['aside'])} for other programs reading this disk "
                     f"({fmt_bytes(int(w['others']))} read by them)")
    if w["held"] >= 1:
        busy = f"drive {w['busy']:.0f}% busy, " if w["busy"] is not None else ""
        waits.append(f"{'waited ' if not waits else ''}{part(w['held'])} for the busy target "
                     f"({busy}allowed {fmt_bytes(w['rate'])}/s)")
    return "; ".join(bits + waits + [f"worked {part(worked)} (reading, hashing, saving)"])


_local = threading.local()


@contextlib.contextmanager
def _with_bucket(bucket: Bucket | None) -> Iterator[Bucket | None]:
    before = getattr(_local, "bucket", None)
    _local.bucket = bucket
    try:
        yield bucket
    finally:
        _local.bucket = before


def limited(rate: int) -> contextlib.AbstractContextManager[Bucket | None]:
    """Reads made by this thread inside the block are capped at ``rate``
    bytes a second (0: no cap). One reader thread works on one disk, so this
    is a cap per disk."""
    return _with_bucket(Bucket(rate) if rate > 0 else None)


def for_disk(settings: dict, folder: str | Path | None, proc: str | Path = "/proc",
             sys_block: str | Path = "/sys/dev/block",
             on_aside: Callable[[float], None] | None = None,
             checkpoint: Callable[[], None] | None = None,
             on_report: Callable[[dict], None] | None = None) -> contextlib.AbstractContextManager[Bucket | None]:
    """The limit for one disk's reader thread: the busy target when the
    drive holding ``folder`` can be found, else the fixed cap (or none at
    full speed). ``on_aside(bps)`` is told when the reader steps aside for
    another program; ``checkpoint()`` is called while it waits."""
    target = busy_target(settings)
    if target and folder is not None:
        devices = drives_of(folder, proc, sys_block)
        if devices:
            others = None
            if step_aside(settings):
                def others() -> int | None:
                    io, own = drive_io(devices, proc), own_reads(proc)
                    if io is None or own is None:
                        return None
                    # Unraid reads the old block before it writes the new one and its
                    # parity (read/modify/write): as many bytes read as written.
                    return io[0] - own - io[1]
            return _governed(Governor(lambda: busy_ms(devices, proc), target, others=others, on_aside=on_aside,
                                      checkpoint=checkpoint, on_report=on_report))
    return limited(limit_bytes(settings))


def seldom(fn: Callable[[float], None], every: float = ASIDE_LOG_SECONDS,
           clock=time.monotonic) -> Callable[[float], None]:
    """``fn``, but called at most once every ``every`` seconds (for the scan log)."""
    last = [-every]

    def call(bps: float) -> None:
        if clock() - last[0] >= every:
            last[0] = clock()
            fn(bps)
    return call


# Native ids of the threads reading one disk each under a governor: what one
# of them read is not "deedoop" for the drives the others read.
_disk_threads: set[int] = set()
_disk_threads_lock = threading.Lock()


@contextlib.contextmanager
def _governed(gov: Governor) -> Iterator[Bucket | None]:
    me = threading.get_native_id()
    with _disk_threads_lock:
        _disk_threads.add(me)
    try:
        with _with_bucket(gov) as b:
            yield b
    finally:
        with _disk_threads_lock:
            _disk_threads.discard(me)


@contextlib.contextmanager
def helper() -> Iterator[None]:
    """Around a run of ExifTool or ffmpeg for this thread: their reads are not
    the thread's, so the drive is not judged for other readers meanwhile."""
    b = getattr(_local, "bucket", None)
    if isinstance(b, Governor):
        b.helpers += 1
        b.helper_seen = True
    try:
        yield
    finally:
        if isinstance(b, Governor):
            b.helpers -= 1


def spend(n: int, files: int = 0) -> None:
    """Called by every reader before it reads ``n`` bytes of a file on /mnt,
    with ``files=1`` when it is the first read of a file."""
    if n > 0:
        _local.file_bytes = getattr(_local, "file_bytes", 0) + n
    b = getattr(_local, "bucket", None)
    if b is not None and (n > 0 or files):
        b.spend(n, files)


def file_reads() -> int:
    """Bytes of files on /mnt this thread has read so far (what it passed to
    :func:`spend`). The index's pacing takes them off the thread's I/O counters:
    a disk thread that hashes a file and then saves its hash must not pay for
    the file a second time from the index's budget (indexpace.py)."""
    return getattr(_local, "file_bytes", 0)


# Bytes deedoop's index work asked of an index that sits behind /mnt/user
# (FUSE). The share layer (shfs) reads the array disk for deedoop, so the
# kernel counts those reads for shfs, not for deedoop: without this tally every
# index read looked like "another program reads this disk" and index work
# stepped aside from itself every few seconds (job 32, 2026-12-17).
_share_reads = 0
_share_lock = threading.Lock()


def note_share_reads(n: int) -> None:
    global _share_reads
    if n > 0:
        with _share_lock:
            _share_reads += n


def share_reads() -> int:
    return _share_reads


def current() -> Bucket | None:
    """This thread's bucket, if any (for the status line)."""
    return getattr(_local, "bucket", None)


# -- which drive a folder is on ----------------------------------------------------------


def _read(path: Path) -> str | None:
    try:
        return path.read_text()
    except (OSError, ValueError):
        return None


# -- the whole server ---------------------------------------------------------------------

# Hold heavy index work while the server as a whole is stalled (2026-12-16:
# "make sure ... solutions won't starve the server or mitigate in case it could
# happen"). The kernel's pressure figures (PSI, /proc/pressure) say what share of
# the last 10 s every running program waited for the disks ("full") or for memory;
# they count the whole host, also from inside a container. The limits leave room
# for deedoop's own paced work and stop it when the server is in trouble: the
# 0.47.0 upgrade left Unraid's terminal unable to open.
STRAIN_IO_FULL = 40.0    # % of the last 10 s every running program waited for the disks
STRAIN_MEM_FULL = 10.0   # ... or for memory
STRAIN_BLOCKED = 8       # without PSI: programs waiting for the disks right now
STRAIN_CALM = 0.5        # a wait ends below this share of each limit


def _psi_full(text: str | None) -> float | None:
    for line in (text or "").splitlines():
        if line.startswith("full "):
            for part in line.split()[1:]:
                if part.startswith("avg10="):
                    try:
                        return float(part[6:])
                    except ValueError:
                        return None
    return None


def host_strain(proc: str | Path = "/proc") -> dict[str, float]:
    """How strained the whole server is: ``io`` and ``memory`` (PSI "full"
    avg10, %), or ``blocked`` (programs waiting for the disks, /proc/stat)
    where the kernel has no PSI. Empty when neither can be read."""
    proc = Path(proc)
    io, mem = _psi_full(_read(proc / "pressure" / "io")), _psi_full(_read(proc / "pressure" / "memory"))
    if io is not None or mem is not None:
        return {k: v for k, v in (("io", io), ("memory", mem)) if v is not None}
    for line in (_read(proc / "stat") or "").splitlines():
        if line.startswith("procs_blocked "):
            try:
                return {"blocked": float(line.split()[1])}
            except (IndexError, ValueError):
                break
    return {}


def strained(strain: dict[str, float], calm: bool = False) -> bool:
    """Whether ``strain`` is over the limits; with ``calm``, whether it is not
    yet under ``STRAIN_CALM`` of them (a wait goes on)."""
    share = STRAIN_CALM if calm else 1.0
    limits = {"io": STRAIN_IO_FULL, "memory": STRAIN_MEM_FULL, "blocked": STRAIN_BLOCKED}
    return any(strain.get(k, 0.0) >= limits[k] * share for k in limits)


def describe_strain(strain: dict[str, float]) -> str:
    bits = []
    if "io" in strain:
        bits.append(f"programs all waiting for the disks {strain['io']:.0f}% of the time")
    if "memory" in strain:
        bits.append(f"for memory {strain['memory']:.0f}%")
    if "blocked" in strain:
        bits.append(f"{strain['blocked']:.0f} programs waiting for the disks")
    return ", ".join(bits) or "no figures"


def drives_of(folder: str | Path, proc: str | Path = "/proc", sys_block: str | Path = "/sys/dev/block") -> list[str]:
    """The whole drives (as /proc/diskstats names them) holding ``folder``.

    The folder's device number leads to its block device in /sys. A partition
    becomes its drive; an encrypted or LVM device (dm-N) becomes the drives
    under it. On Unraid, array disk N is md N (``mdN`` or ``mdNp1``) and
    /proc/mdstat names its physical drive (``rdevName.N``). Empty when nothing
    could be found, for example /mnt/user (shfs spans every disk)."""
    try:
        st = os.stat(folder)
    except OSError:
        return []
    sys_block = Path(sys_block)
    try:
        node = (sys_block / f"{os.major(st.st_dev)}:{os.minor(st.st_dev)}").resolve(strict=True)
    except (OSError, RuntimeError):
        return []
    mdstat = _read(Path(proc) / "mdstat") or ""
    return sorted(set(_whole_drives(node, mdstat, 0)))


def _whole_drives(node: Path, mdstat: str, depth: int) -> list[str]:
    if depth > 4:
        return []
    if (node / "partition").exists():
        node = node.parent
    name = node.name
    m = re.fullmatch(r"md(\d+)(?:p\d+)?", name)
    if m:
        dev = re.search(rf"^rdevName\.{m.group(1)}=(\w+)$", mdstat, re.M)
        # md's own counters say nothing about how busy the drive is: without
        # mdstat's drive name, fall back to the fixed cap.
        return [dev.group(1)] if dev else []
    slaves = node / "slaves"
    try:
        under = sorted(slaves.iterdir()) if slaves.is_dir() else []
    except OSError:
        under = []
    if under:
        out: list[str] = []
        for s in under:
            try:
                out += _whole_drives(s.resolve(strict=True), mdstat, depth + 1)
            except (OSError, RuntimeError):
                continue
        return out
    return [name]


def busy_ms(devices: list[str], proc: str | Path = "/proc") -> dict[str, int] | None:
    """Each drive's busy time so far in milliseconds (io_ticks, field 13 of
    /proc/diskstats). None when a drive is missing."""
    text = _read(Path(proc) / "diskstats")
    if text is None:
        return None
    ticks: dict[str, int] = {}
    for line in text.splitlines():
        f = line.split()
        if len(f) >= 13 and f[2] in devices and f[12].isdigit():
            ticks[f[2]] = int(f[12])
    return ticks if len(ticks) == len(devices) else None


def drive_io(devices: list[str], proc: str | Path = "/proc") -> tuple[int, int] | None:
    """(bytes read, bytes written) to these drives so far (sectors read and
    written, fields 6 and 10 of /proc/diskstats, are 512 bytes whatever the
    drive's sector size). None when a drive is missing."""
    text = _read(Path(proc) / "diskstats")
    if text is None:
        return None
    read = written = 0
    found = set()
    for line in text.splitlines():
        f = line.split()
        if len(f) >= 13 and f[2] in devices and f[5].isdigit() and f[9].isdigit():
            read += int(f[5]) * 512
            written += int(f[9]) * 512
            found.add(f[2])
    return (read, written) if len(found) == len(devices) else None


def drive_reads(devices: list[str], proc: str | Path = "/proc") -> int | None:
    """Bytes read from these drives so far. None when a drive is missing."""
    io = drive_io(devices, proc)
    return None if io is None else io[0]


def _io_read_bytes(path: Path) -> int | None:
    m = re.search(r"^read_bytes:\s*(\d+)$", _read(path) or "", re.M)
    return int(m.group(1)) if m else None


def process_reads(proc: str | Path = "/proc") -> int | None:
    """Bytes deedoop as a whole has had read from storage so far: the job's
    process with every thread, the web process that started it, and the index
    reads the share layer made for them. For the index's own drive, where any
    of deedoop's reads is deedoop's (indexpace.py)."""
    proc = Path(proc)
    total = _io_read_bytes(proc / "self" / "io")
    if total is None:
        return None
    return total + (_io_read_bytes(proc / str(os.getppid()) / "io") or 0) + share_reads()


def own_reads(proc: str | Path = "/proc") -> int | None:
    """Bytes deedoop's job process has had read from storage so far, less what
    its other disk threads read: this thread's reads plus the index's, the
    finished ExifTool and ffmpeg runs' and other threads'; and what the
    process that started the job (deedoop's web pages, reading the same
    index) read. Needs the kernel's per-task I/O accounting; None without it."""
    proc = Path(proc)
    total = _io_read_bytes(proc / "self" / "io")
    if total is None:
        return None
    total += _io_read_bytes(proc / str(os.getppid()) / "io") or 0
    total += share_reads()  # the index's reads that shfs made for deedoop
    me = threading.get_native_id()
    with _disk_threads_lock:
        others = [t for t in _disk_threads if t != me]
    return total - sum(_io_read_bytes(proc / "self" / "task" / str(t) / "io") or 0 for t in others)


# -- the CPU -----------------------------------------------------------------------------

_gentle_cpu = False


def set_cpu_pace(pace: str) -> None:
    """In the job's process: how much CPU its helpers may take (see
    :func:`decode_args`)."""
    global _gentle_cpu
    _gentle_cpu = pace == "gentle"


def decode_args() -> list[str]:
    """ffmpeg options for a gentle job: one decoding thread and one filter
    thread, instead of one per core, so a Jellyfin or Plex transcode keeps the
    cores. Fingerprints read a few frames and two minutes of sound, so they
    hardly slow down."""
    return ["-threads", "1", "-filter_threads", "1"] if _gentle_cpu else []


CPU_SHARES = 256  # the template's --cpu-shares: about a tenth of a default container's share


def cpu_share_note(cgroup: str | Path = "/sys/fs/cgroup") -> str | None:
    """A Setup tip when the container still has Docker's default CPU share,
    the same as every other container's, whatever its processes' priority.
    None when the share is already lower or cannot be read."""
    cg = Path(cgroup)
    weight = _read(cg / "cpu.weight")  # cgroup v2: 100 by default, --cpu-shares=256 gives 10
    shares = _read(cg / "cpu" / "cpu.shares") or _read(cg / "cpu,cpuacct" / "cpu.shares")  # v1: 1024 by default
    try:
        default = int(weight) >= 100 if weight else int(shares) >= 1024 if shares else False
    except ValueError:
        return None
    if not default:
        return None
    return (f"deedoop has the same CPU share as every other container, so while ffmpeg or ExifTool work it competes "
            f"with Jellyfin or Plex as an equal. Add --cpu-shares={CPU_SHARES} to Extra Parameters in the "
            "container's settings (Advanced view): deedoop then gets the CPU that the others leave over, and all of "
            "it when they are idle.")


# -- where the index lives ---------------------------------------------------------------


def _mount_of(path: Path, mountinfo: str) -> tuple[str, str] | None:
    """(root inside the mounted file system, file system type) of the mount
    holding ``path``, from /proc/self/mountinfo."""
    best: tuple[int, str, str] | None = None
    target = str(path).rstrip("/") or "/"
    try:
        lines = Path(mountinfo).read_text().splitlines()
    except OSError:
        return None
    for line in lines:
        left, sep, right = line.partition(" - ")
        f = left.split()
        if not sep or len(f) < 5 or not right.split():
            continue
        point = f[4].replace("\\040", " ")
        if (target == point or target.startswith(point.rstrip("/") + "/")) and (best is None or len(point) > best[0]):
            best = (len(point), f[3].replace("\\040", " "), right.split()[0])
    return (best[1], best[2]) if best else None


def index_place(config_dir: Path, mnt: Path, db_name: str = "deedoop.db",
                mountinfo: str = "/proc/self/mountinfo") -> dict:
    """Where the index database lives: the array disks holding it (every write
    there also updates parity) and whether /config goes through /mnt/user
    (``shfs``, Unraid's share layer, which every container goes through)."""
    m = _mount_of(config_dir, mountinfo)
    if m is None:
        return {"array": [], "shfs": False}
    root, fstype = m
    rel = root.strip("/")
    return {"array": sorted(d.name for d in mnt.glob("disk[0-9]*") if rel and (d / rel / db_name).is_file()),
            "shfs": fstype == "fuse.shfs"}


@functools.cache
def index_on_array(config_dir: Path, mnt: Path) -> bool:
    """Checked once per process: moving /config needs a container restart."""
    return bool(index_place(config_dir, mnt)["array"])


def index_notes(config_dir: Path, mnt: Path, db_name: str = "deedoop.db",
                mountinfo: str = "/proc/self/mountinfo") -> list[dict[str, str]]:
    """Setup notes when where the index lives slows other containers down.
    Empty when it is fine or cannot be told."""
    place = index_place(config_dir, mnt, db_name, mountinfo)
    notes = []
    if place["array"]:
        notes.append({"level": "err", "text": (
            f"The index is on the array ({', '.join(place['array'])}), so every write also updates parity. "
            "deedoop already saves scan results in memory and writes them about once a minute. Best: keep /config "
            "on an SSD outside the array (a pool, or an unassigned disk), even a small one; the index needs a "
            "few GB at most."), "guide": "/guide/array"})
    if place["shfs"]:
        notes.append({"level": "tip", "text": (
            "/config is mapped through /mnt/user, Unraid's share layer, which every container goes through. "
            "Mapping it to the disk or pool that holds it, for example /mnt/disk1/appdata/deedoop or "
            "/mnt/cache/appdata/deedoop, takes the index writes off it.")})
    return notes


def array_checklist(place: dict, settings: dict, thumbs_dir: Path, config_dir: Path, slots: int) -> list[dict]:
    """This server's setup as the in-app guide shows it (/guide/array): one row
    per thing that matters while the index is on the array, ``ok`` when it is
    already as good as it gets without an SSD."""
    on_array = bool(place["array"])
    return [
        {"label": "Where the index is", "ok": not on_array,
         "now": f"on the array ({', '.join(place['array'])})" if on_array else "not on an array disk",
         "fix": "An SSD outside the array (a pool or an unassigned disk) takes every index write off parity."},
        {"label": "How /config is mapped", "ok": not place["shfs"],
         "now": "through /mnt/user (Unraid's share layer)" if place["shfs"] else "directly",
         "fix": "Map Appdata to the disk that holds it, for example /mnt/disk1/appdata/deedoop."},
        {"label": "Scan speed", "ok": pace_of(settings) == "gentle",
         "now": "Gentle" if pace_of(settings) == "gentle" else "Full speed",
         "fix": "Gentle reads only when other containers are not waiting on a disk, and caps each disk."},
        {"label": "Disks read at once", "ok": slots <= SHARED_MAX_DISKS or bool(busy_target(settings)),
         "now": str(slots) + (f", each kept about {busy_target(settings)}% busy" if busy_target(settings) else ""),
         "fix": f"{SHARED_MAX_DISKS} at most with a fixed MB/s cap: each disk read also competes with the index "
                "writes for the controller. With Gentle's busy target, a disk holding the index slows down by "
                "itself while the index is written."},
    ]
