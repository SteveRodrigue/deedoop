"""Gentle on the server: every heavy piece of work on the index is paced.

Scans have always paced their reads of your files (pace.py). Work on the
index itself was not: the database upgrades, the compactor that gives space
back, group and pair rebuilds and saved totals read and wrote the index as fast
as the disk went. With the index on an array disk and no cache pool, the 0.46.0
upgrade (copying 7 GB of similar-photo pairs) did that for an hour and made
Steve's whole server stop answering (2026-12-16): Docker, the web UI, every
container on that disk waited behind it, and the kernel's unwritten-data limit
stalled every program that wrote anything.

Now every connection that :func:`deedoop.db.connect` opens for work (all but
the web pages' own, which only read a little at a time) is paced, whatever the
code does with it, so a new heavy path cannot forget:

* SQLite calls a progress handler every few thousand steps of a statement,
  also in the middle of one long statement (a ``DROP TABLE``, a
  ``CREATE INDEX``, a ``VACUUM``). The handler reads how much the thread has
  read from and written to storage so far (the kernel's per-thread I/O
  accounting, ``/proc/thread-self/io``) and spends it from one budget the
  whole process shares. Pages already in memory cost nothing; a write counts
  twice, for the parity update an array disk makes with it.
* The budget is the scans' governor (:class:`pace.Governor`) on the drive that
  holds the index: it keeps that drive near the busy target set in Setup
  (``busy_target_pct``, 50% by default) and steps aside while another program
  reads it. It does this even at full scan speed: the index is shared with
  every other container on that disk. Where the drive cannot be found, a fixed
  budget of ``FALLBACK_BPS`` holds.
* Because writes are paid for when they are made, the kernel never collects
  gigabytes of unwritten data that every other program then waits behind.

It sleeps in the thread that does the work, so a paced statement takes longer
but never uses more of the disk than its share. Pages keep answering: they
read through their own connections, which are not paced.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from pathlib import Path

from . import pace

FALLBACK_BPS = 16_000_000   # bytes a second when the index's drive cannot be found
WRITE_WEIGHT = 2            # a write costs this many reads (parity: read, modify, write)
CHECK_SECONDS = 0.05        # the thread's I/O counters are read at most this often
STEPS = 5_000               # SQLite steps between two calls of the progress handler

_lock = threading.Lock()
_budget: pace.Bucket | None = None
_target = pace.DEFAULT_BUSY_PCT
_seen: dict[int, tuple[float, int]] = {}  # native thread id -> (last look, its I/O so far)
_slept = 0.0                             # seconds spent waiting, for the log and tests
_warned = False
log = logging.getLogger("deedoop.indexpace")


def set_target(settings: dict) -> None:
    """The busy target from Setup. A full-speed scan setting does not turn
    this off (``busy_target`` is 0 then): the index stays gentle."""
    global _target, _budget
    try:
        pct = int(settings.get("busy_target_pct") or pace.DEFAULT_BUSY_PCT)
    except (TypeError, ValueError):
        pct = pace.DEFAULT_BUSY_PCT
    pct = max(pace.MIN_BUSY_PCT, min(pct, pace.MAX_BUSY_PCT))
    with _lock:
        if pct != _target:
            _target, _budget = pct, None  # made again with the new target


def _drives(db_path: Path) -> list[str]:
    """The drives holding the index: through /mnt/user (shfs), the array disk
    that has the file, else the folder's own device."""
    config_dir = Path(db_path).parent
    mnt = Path(os.environ.get("DEEDOOP_MNT", "/mnt"))
    try:
        place = pace.index_place(config_dir, mnt, Path(db_path).name)
    except OSError:
        place = {"array": []}
    drives: list[str] = []
    for disk in place.get("array") or []:
        drives += pace.drives_of(mnt / disk)
    return sorted(set(drives)) or pace.drives_of(config_dir)


def _make_budget(db_path: Path) -> pace.Bucket:
    devices = _drives(db_path)
    if not devices:
        return pace.Bucket(FALLBACK_BPS, burst=1.0)

    def others() -> int | None:
        io, own = pace.drive_io(devices), pace.own_reads()
        if io is None or own is None:
            return None
        return io[0] - own - io[1]  # reads parity makes for a write are not another program
    return pace.Governor(lambda: pace.busy_ms(devices), _target, others=others)


def _io_so_far(tid: int) -> int | None:
    """Bytes this thread has had read from and written to storage, writes
    weighted; None without per-thread I/O accounting (not Linux)."""
    for path in ("/proc/thread-self/io", f"/proc/self/task/{tid}/io"):
        try:
            text = Path(path).read_text()
        except OSError:
            continue
        got = dict(line.split(": ", 1) for line in text.splitlines() if ": " in line)
        try:
            return int(got["read_bytes"]) + WRITE_WEIGHT * max(0, int(got["write_bytes"]) - int(
                got.get("cancelled_write_bytes", 0)))
        except (KeyError, ValueError):
            return None
    return None


def charge(db_path: Path | str) -> None:
    """Called from a paced connection's progress handler: pay for what this
    thread read and wrote since the last look, waiting if the budget says so."""
    global _budget, _slept
    tid = threading.get_native_id()
    now = time.monotonic()
    last = _seen.get(tid)
    if last is not None and now - last[0] < CHECK_SECONDS:
        return
    io = _io_so_far(tid)
    if io is None:
        global _warned
        if not _warned:
            _warned = True
            log.warning("This kernel does not count I/O per thread: index work falls back to its batches' pace")
        return
    _seen[tid] = (now, io)
    if last is None or io <= last[1]:
        return
    with _lock:  # one budget for the process: two threads share the drive's share
        if _budget is None:
            _budget = _make_budget(Path(db_path))
        began = time.monotonic()
        _budget.spend(io - last[1])
        _slept += time.monotonic() - began


def slept() -> float:
    return _slept


def reset() -> None:
    """Forget the budget and the threads seen (tests, a new target)."""
    global _budget, _slept
    with _lock:
        _budget, _slept = None, 0.0
        _seen.clear()
