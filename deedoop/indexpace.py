"""Gentle on the server: every heavy piece of work on the index is paced.

Scans have always paced their reads of your files (pace.py). Work on the
index itself was not: the database upgrades, the compactor that gives space
back, group and pair rebuilds and saved totals read and wrote the index as fast
as the disk went. With the index on an array disk and no cache pool, the 0.46.0
upgrade (copying 7 GB of similar-photo pairs) did that for an hour and made
a user's whole server stop answering (2026-12-16): Docker, the web UI, every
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
* What counts is the larger of the storage counters and the read/write call
  counters. Through /mnt/user (Unraid's default mapping) the index is a FUSE
  file and the share layer does the disk I/O, so the storage counters stay at
  0: 0.47.0 counted only those and its upgrade ran unpaced there, again
  leaving a user's server unable to open a terminal (2026-12-16).
* Whatever the pace, index work also waits while the whole server is strained
  (:func:`wait_for_calm`, the kernel's pressure figures): a safety net for
  what the drive's busy share cannot see (parity, the share layer, memory).
* Because writes are paid for when they are made, the kernel never collects
  gigabytes of unwritten data that every other program then waits behind.

It sleeps in the thread that does the work, so a paced statement takes longer
but never uses more of the disk than its share. Pages keep answering: they
read through their own connections, which are not paced.
"""

from __future__ import annotations

import collections
import logging
import os
import threading
import time
from collections.abc import Callable
from pathlib import Path

from . import pace

FALLBACK_BPS = 16_000_000   # bytes a second when the index's drive cannot be found
WRITE_WEIGHT = 2            # a write costs this many reads (parity: read, modify, write)
CHECK_SECONDS = 0.05        # the thread's I/O counters are read at most this often
STEPS = 5_000               # SQLite steps between two calls of the progress handler
STRAIN_CHECK_SECONDS = 1.0  # the server's strain is looked at at most this often
STRAIN_WAIT_SECONDS = 2.0   # and this often while index work waits for it

_lock = threading.Lock()
_budget: pace.Bucket | None = None
_target = pace.DEFAULT_BUSY_PCT
_seen: dict[int, tuple[float, tuple[int, int, int, int], int]] = {}  # native thread id -> (last look, its I/O, its file reads)
_via_share: bool | None = None            # the index sits behind /mnt/user (FUSE): shfs reads the disk for us
_waits: dict[int, collections.deque[tuple[float, float, str]]] = {}  # thread ident -> (end, seconds, why) of its waits
WAIT_WINDOW = 300.0                       # the heartbeat looks at the waits of the last five minutes
_strain_seen = -1e9                       # when the server's strain was last looked at
_read = 0                                 # bytes paced work read and wrote, for the waiting page
_written = 0
_samples: collections.deque[tuple[float, int]] = collections.deque(maxlen=40)  # (time, read + written)
_calm_wait: tuple[float, str] | None = None  # (since, why) while waiting for the server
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


def _share(db_path: Path) -> bool:
    """Whether the index is a FUSE file behind /mnt/user (looked at once)."""
    global _via_share
    if _via_share is None:
        mnt = Path(os.environ.get("DEEDOOP_MNT", "/mnt"))
        try:
            _via_share = bool(pace.index_place(Path(db_path).parent, mnt, Path(db_path).name).get("shfs"))
        except OSError:
            _via_share = False
    return _via_share


def _make_budget(db_path: Path) -> pace.Bucket:
    devices = _drives(db_path)
    if not devices:
        return pace.Bucket(FALLBACK_BPS, burst=1.0)

    def others() -> int | None:
        # Every read deedoop makes is its own on the index's drive, whichever
        # thread or process makes it, and so are the ones shfs makes for the
        # index (pace.process_reads). Job 32 (2026-12-17) counted only the
        # calling thread's storage reads: behind /mnt/user those are 0, so the
        # index's own reads were "another program" and index work stepped
        # aside from itself, 15 s at a time, for hours.
        io, own = pace.drive_io(devices), pace.process_reads()
        if io is None or own is None:
            return None
        return io[0] - own - io[1]  # reads parity makes for a write are not another program
    return pace.Governor(lambda: pace.busy_ms(devices), _target, others=others)


def _io_so_far(tid: int) -> tuple[int, int, int, int] | None:
    """This thread's I/O counters so far: (bytes read from storage, bytes asked
    for by read calls, bytes written to storage, bytes given to write calls).
    None without per-thread I/O accounting (not Linux).

    Both kinds are needed. With /config mapped through /mnt/user (Unraid's
    default), the index is a FUSE file: the share layer (``shfs``) reads and
    writes the disk for deedoop, so this thread's storage counters stay at 0
    whatever it does. That left 0.47.0's upgrade unpaced on a user's server
    (2026-12-16). The call counters always count; they also count pages the
    kernel already had in memory, which only makes the pace more careful."""
    for path in ("/proc/thread-self/io", f"/proc/self/task/{tid}/io"):
        try:
            text = Path(path).read_text()
        except OSError:
            continue
        got = dict(line.split(": ", 1) for line in text.splitlines() if ": " in line)
        try:
            return (int(got["read_bytes"]), int(got["rchar"]),
                    max(0, int(got["write_bytes"]) - int(got.get("cancelled_write_bytes", 0))), int(got["wchar"]))
        except (KeyError, ValueError):
            return None
    return None


def _moved(before: tuple[int, int, int, int], now: tuple[int, int, int, int], files: int = 0) -> tuple[int, int]:
    """(read, written) between two looks: the larger of the storage and the call
    counts, less ``files``, the bytes of files on /mnt the thread read meanwhile
    (a disk thread hashes a file, then saves its hash: the file was paid for
    by that disk's own pace, it is not index work)."""
    read = max(now[0] - before[0], now[1] - before[1], 0)
    return max(read - max(files, 0), 0), max(now[2] - before[2], now[3] - before[3], 0)


def _cost(before: tuple[int, int, int, int], now: tuple[int, int, int, int], files: int = 0) -> int:
    """What the I/O between two looks costs, a write counting ``WRITE_WEIGHT`` times."""
    read, write = _moved(before, now, files)
    return read + WRITE_WEIGHT * write


def charge(db_path: Path | str, stop: Callable[[], bool] | None = None) -> None:
    """Called from a paced connection's progress handler: pay for what this
    thread read and wrote since the last look, waiting if the budget says so,
    and wait while the whole server is strained (:func:`wait_for_calm`).
    ``stop()`` returning True ends a wait early (the job is stopping)."""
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
        wait_for_calm(stop)
        return
    files = pace.file_reads()
    _seen[tid] = (now, io, files)
    cost = 0
    if last is not None:
        moved = _moved(last[1], io, files - last[2])
        cost = moved[0] + WRITE_WEIGHT * moved[1]
        _note(*moved, now)
        if _share(Path(db_path)):
            pace.note_share_reads(moved[0])
    if cost > 0:
        began = time.monotonic()
        why = "pace"
        with _lock:  # one budget for the process: two threads share the drive's share
            if _budget is None:
                _budget = _make_budget(Path(db_path))
            if getattr(_budget, "aside", False):
                why = "aside"
            _budget.spend(cost)
            waited = time.monotonic() - began
            _slept += waited
        _noted_wait(waited, why)
    began = time.monotonic()
    wait_for_calm(stop)
    _noted_wait(time.monotonic() - began, "strain")


def _noted_wait(seconds: float, why: str) -> None:
    """Remember this thread's wait for the heartbeat (:func:`thread_waits`)."""
    if seconds < 0.01:
        return
    q = _waits.setdefault(threading.get_ident(), collections.deque(maxlen=2_000))
    q.append((time.time(), seconds, why))


def thread_waits(now: float | None = None) -> dict[str, dict]:
    """Per thread (ident, as text), how long its index work waited to stay
    gentle in the last ``WAIT_WINDOW`` seconds and the main reason: 'aside'
    (another program reads the index's drive), 'strain' (the whole server is
    struggling) or 'pace' (the drive is at its busy target). For the heartbeat,
    which says it rather than "still on ..." (job 32, 2026-12-17)."""
    now = time.time() if now is None else now
    out: dict[str, dict] = {}
    for t, q in list(_waits.items()):
        recent = [(s, why) for end, s, why in list(q) if now - end <= WAIT_WINDOW]
        if not recent:
            continue
        by: dict[str, float] = collections.defaultdict(float)
        for s, why in recent:
            by[why] += s
        out[str(t)] = {"waited": sum(by.values()), "why": max(by, key=by.__getitem__)}
    return out


def wait_for_calm(stop: Callable[[], bool] | None = None, force: bool = False) -> None:
    """Wait while the whole server is strained: programs stalled on the disks
    or on memory (:func:`pace.host_strain`), whatever the cause (a parity
    update, the share layer, another container). Looked at once every
    ``STRAIN_CHECK_SECONDS`` at most; a wait ends once the strain has fallen
    below half its limit, or when ``stop()`` says so. Also called before a
    step SQLite cannot pause, so it never starts while the server struggles."""
    global _strain_seen, _slept
    now = time.monotonic()
    if not force and now - _strain_seen < STRAIN_CHECK_SECONDS:
        return
    _strain_seen = now
    strain = pace.host_strain()
    if not pace.strained(strain):
        return
    global _calm_wait
    log.warning("The server is struggling (%s): index work waits until it calms down", pace.describe_strain(strain))
    began = time.monotonic()
    try:
        while pace.strained(strain, calm=True):
            _calm_wait = (began, pace.describe_strain(strain))
            if stop is not None and stop():
                break
            time.sleep(STRAIN_WAIT_SECONDS)
            strain = pace.host_strain()
    finally:
        _calm_wait = None
    waited = time.monotonic() - began
    _slept += waited
    log.warning("The server is calm again after %s: index work goes on", pace.fmt_seconds(waited))


def slept() -> float:
    return _slept


def _note(read: int, written: int, now: float) -> None:
    global _read, _written
    _read += read
    _written += written
    if not _samples or now - _samples[-1][0] >= 3:
        _samples.append((now, _read + _written))


def activity() -> dict:
    """What paced work has done in this process, for the waiting page and the
    log: bytes read and written, the rate over about the last minute, seconds
    waited to stay gentle, and why it waits for the server right now, if it does."""
    now = time.monotonic()
    rate = None
    recent = [s for s in _samples if now - s[0] <= 75]
    if len(recent) >= 2 and recent[-1][0] > recent[0][0]:
        rate = (recent[-1][1] - recent[0][1]) / (now - recent[0][0])
    elif _samples and now - _samples[-1][0] > 75:
        rate = 0.0
    wait = _calm_wait
    return {"read": _read, "written": _written, "rate": rate, "slept": _slept,
            "calm_wait": None if wait is None else {"seconds": now - wait[0], "why": wait[1]}}


def describe_activity() -> str:
    """"read 1.2 GB, wrote 310.0 MB, 2.1 MB/s lately, waited 35 min to stay gentle"."""
    a = activity()
    bits = [f"read {pace.fmt_bytes(a['read'])}", f"wrote {pace.fmt_bytes(a['written'])}"]
    if a["rate"] is not None:
        bits.append(f"{pace.fmt_bytes(int(a['rate']))}/s lately")
    if a["slept"] >= 1:
        bits.append(f"waited {pace.fmt_seconds(a['slept'])} to stay gentle on the server")
    if a["calm_wait"]:
        bits.append(f"waiting for the server to calm down ({a['calm_wait']['why']})")
    return ", ".join(bits)


def reset() -> None:
    """Forget the budget and the threads seen (tests, a new target)."""
    global _budget, _slept, _strain_seen, _read, _written, _calm_wait, _via_share
    with _lock:
        _budget, _slept, _strain_seen, _read, _written, _calm_wait = None, 0.0, -1e9, 0, 0, None
        _via_share = None
        pace._share_reads = 0
        _seen.clear()
        _waits.clear()
        _samples.clear()
