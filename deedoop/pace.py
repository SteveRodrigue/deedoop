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
* A read cap per disk (gentle only): each disk's reader thread spends from its
  own token bucket before every read, so one disk is never read faster than
  ``read_limit_mbps``. This holds whatever the scheduler does.
* Fewer, larger index commits (gentle only): new rows and hashes are written
  every ``GENTLE_FLUSH_SECONDS`` instead of every 2 seconds, so the cache pool
  sees fewer small writes.
"""

from __future__ import annotations

import contextlib
import ctypes
import functools
import logging
import platform
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path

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
# The benchmark proposes at most this many disks at once while the scan shares
# the server; full speed may use every disk the benchmark found worth it.
SHARED_MAX_DISKS = 2

# ioprio_set(2): which, class and level.
IOPRIO_WHO_PROCESS = 1
IOPRIO_CLASS_BE, IOPRIO_CLASS_IDLE = 2, 3
IOPRIO_CLASS_SHIFT = 13
_SYS_IOPRIO_SET = {"x86_64": 251, "amd64": 251, "aarch64": 30, "arm64": 30, "i686": 289, "i386": 289,
                   "armv7l": 314, "armv6l": 314}


def pace_of(settings: dict) -> str:
    return settings.get("scan_pace") if settings.get("scan_pace") in PACES else "gentle"


def limit_bytes(settings: dict) -> int:
    """Bytes per second one disk may be read at, 0 for no cap."""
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
    if pace_of(settings) == "gentle":
        return f"gentle: other programs' disk reads first, at most {limit_bytes(settings) // 1_000_000} MB/s per disk"
    return "full speed"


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

    def spend(self, n: int) -> None:
        now = self.clock()
        self.t = max(self.t, now - self.burst) + n / self.rate
        if (wait := self.t - now) > 0:
            self.sleep(wait)


_local = threading.local()


@contextlib.contextmanager
def limited(rate: int) -> Iterator[None]:
    """Reads made by this thread inside the block are capped at ``rate``
    bytes a second (0: no cap). One reader thread works on one disk, so this
    is a cap per disk."""
    before = getattr(_local, "bucket", None)
    _local.bucket = Bucket(rate) if rate > 0 else None
    try:
        yield
    finally:
        _local.bucket = before


def spend(n: int) -> None:
    """Called by every reader before it reads ``n`` bytes of a file on /mnt."""
    b = getattr(_local, "bucket", None)
    if b is not None and n > 0:
        b.spend(n)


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
    thumbs_on_config = thumbs_dir == config_dir / "thumbs" or config_dir in thumbs_dir.parents
    return [
        {"label": "Where the index is", "ok": not on_array,
         "now": f"on the array ({', '.join(place['array'])})" if on_array else "not on an array disk",
         "fix": "An SSD outside the array (a pool or an unassigned disk) takes every index write off parity."},
        {"label": "How /config is mapped", "ok": not place["shfs"],
         "now": "through /mnt/user (Unraid's share layer)" if place["shfs"] else "directly",
         "fix": "Map Appdata to the disk that holds it, for example /mnt/disk1/appdata/deedoop."},
        {"label": "Thumbnails", "ok": not (on_array and thumbs_on_config),
         "now": f"in {thumbs_dir}",
         "fix": "Set the template's Thumbnail cache to /tmp/deedoop-thumbs to keep them in RAM."},
        {"label": "Scan speed", "ok": pace_of(settings) == "gentle",
         "now": "Gentle" if pace_of(settings) == "gentle" else "Full speed",
         "fix": "Gentle reads only when other containers are not waiting on a disk, and caps each disk."},
        {"label": "Disks read at once", "ok": slots <= SHARED_MAX_DISKS,
         "now": str(slots),
         "fix": f"{SHARED_MAX_DISKS} at most: each disk read also competes with the index writes for the controller."},
    ]
