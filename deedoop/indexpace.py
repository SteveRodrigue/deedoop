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
PRUNE_SECONDS = 60.0        # how often exited threads are pruned from _seen and _waits
SLEEP_SLICE = 0.1           # polling slice when stop is a plain callable

_lock = threading.Lock()
_budget: pace.Bucket | None = None
_target = pace.DEFAULT_BUSY_PCT
_seen: dict[int, tuple[float, tuple[int, int, int, int], int]] = {}  # native thread id -> (last look, its I/O, its file reads)
_via_share: bool | None = None            # the index sits behind /mnt/user (FUSE): shfs reads the disk for us
_waits: dict[int, collections.deque[tuple[float, float, str]]] = {}  # thread ident -> (end, seconds, why) of its waits
WAIT_WINDOW = 300.0                       # the heartbeat looks at the waits of the last five minutes
_last_prune = 0.0
_strain_seen = -1e9                       # when the server's strain was last looked at
_read = 0                                 # bytes paced work read and wrote, for the waiting page
_written = 0
_samples: collections.deque[tuple[float, int]] = collections.deque(maxlen=40)  # (time, read + written)
_calm_wait: tuple[float, str] | None = None  # (since, why) while waiting for the server
_slept = 0.0                             # seconds spent waiting, for the log and tests
_warned = False
log = logging.getLogger("deedoop.indexpace")


def set_target(settings: dict | int | None) -> None:
    """The busy target from Setup. A full-speed scan setting does not turn
    this off (``busy_target`` is 0 then): the index stays gentle."""
    global _target, _budget
    raw = settings.get("busy_target_pct") if isinstance(settings, dict) else settings
    try:
        pct = int(raw or pace.DEFAULT_BUSY_PCT)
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
    with _lock:
        if _via_share is not None:
            return _via_share
    mnt = Path(os.environ.get("DEEDOOP_MNT", "/mnt"))
    try:
        via = bool(pace.index_place(Path(db_path).parent, mnt, Path(db_path).name).get("shfs"))
    except OSError:
        via = False
    with _lock:
        if _via_share is None:
            _via_share = via
        return _via_share


def _make_budget(db_path: Path, target: int | None = None) -> pace.Bucket:
    if target is None:
        with _lock:
            target = _target
    devices = _drives(db_path)
    if not devices:
        return pace.Bucket(FALLBACK_BPS, burst=1.0)
    if _share(db_path):
        # Behind /mnt/user (FUSE/shfs), the kernel counts disk reads for shfs,
        # not for deedoop. Counting our own read calls (rchar via share_reads)
        # misses kernel block-device readahead (e.g. 128 KB+ on disk for a
        # single 4 KB SQLite page), filesystem metadata reads, and unpaced
        # web-UI reads, so "another program" falsely fires on deedoop's own
        # random B-tree lookups and stalls index work 4-5 min of every 5 min.
        # Keep the busy-target governor (diskstats io_ticks) and host-strain
        # guard (wait_for_calm), without step-aside.
        return pace.Governor(lambda: pace.busy_ms(devices), target, others=None)

    def others() -> int | None:
        # Every read deedoop makes is its own on the index's drive, whichever
        # thread or process makes it (pace.process_reads).
        io, own = pace.drive_io(devices), pace.process_reads()
        if io is None or own is None:
            return None
        return io[0] - own - io[1]  # reads parity makes for a write are not another program
    return pace.Governor(lambda: pace.busy_ms(devices), target, others=others)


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


def _is_stopped(stop: Callable[[], bool] | threading.Event | None) -> bool:
    if stop is None:
        return False
    if isinstance(stop, threading.Event):
        return stop.is_set()
    return bool(stop())


def _stop_event(stop: Callable[[], bool] | threading.Event | None) -> threading.Event | None:
    if isinstance(stop, threading.Event):
        return stop
    owner = getattr(stop, "__self__", None)
    if isinstance(owner, threading.Event) and getattr(stop, "__func__", None) is threading.Event.is_set:
        return owner
    return None


def _sleep_interruptible(seconds: float, stop: Callable[[], bool] | threading.Event | None = None,
                         sleep_fn: Callable[[float], None] | None = None) -> None:
    if seconds <= 0 or _is_stopped(stop):
        return
    if sleep_fn is not None:
        rem = seconds
        while rem > 0 and not _is_stopped(stop):
            step = min(rem, SLEEP_SLICE) if stop is not None else rem
            sleep_fn(step)
            rem -= step
        return
    ev = _stop_event(stop)
    if ev is not None:
        ev.wait(seconds)
        return
    if stop is None:
        time.sleep(seconds)
        return
    deadline = time.monotonic() + seconds
    while not _is_stopped(stop):
        rem = deadline - time.monotonic()
        if rem <= 0:
            break
        time.sleep(min(rem, SLEEP_SLICE))


def _prune_threads_locked(now: float, force: bool = False) -> None:
    global _last_prune
    if not force and now - _last_prune < PRUNE_SECONDS and len(_seen) <= 64 and len(_waits) <= 64:
        return
    _last_prune = now
    threads = threading.enumerate()
    live_native = {t.native_id for t in threads if t.native_id is not None}
    live_ident = {t.ident for t in threads if t.ident is not None}
    for tid in [k for k in _seen if k not in live_native]:
        del _seen[tid]
    for ident in [k for k in _waits if k not in live_ident]:
        del _waits[ident]


def _spend_budget(db_path: Path, cost: int, stop: Callable[[], bool] | threading.Event | None) -> tuple[float, str]:
    global _budget
    why = "pace"
    waited = 0.0
    while True:
        if _is_stopped(stop):
            return waited, why
        with _lock:
            budget = _budget
        if budget is None:
            # Build outside _lock: _make_budget reads _target under _lock and touches /proc & /sys.
            made = _make_budget(db_path)
            with _lock:
                if _budget is None:
                    _budget = made
                budget = _budget
        dt = 0.0
        wait = 0.0
        with _lock:  # one budget for the process: two threads share the drive's share
            if _budget is None:
                continue  # set_target() or reset() cleared it meanwhile
            budget = _budget
            if isinstance(budget, pace.Governor):
                budget._adjust()
                if budget.aside:
                    why = "aside"
                    dt = max(0.01, min(pace.GOVERN_SECONDS, budget.aside_until - budget.clock()))
                else:
                    budget.spent += cost
                    wait = pace.Bucket.reserve(budget, cost)
                    budget.window.read += cost
                    budget.asked += cost
            elif type(budget).spend is pace.Bucket.spend:
                wait = budget.reserve(cost)
            else:
                budget.spend(cost)
                return 0.0, why
        sleep_fn = budget.sleep if budget.sleep is not time.sleep else None
        if dt > 0:
            began = time.monotonic()
            _sleep_interruptible(dt, stop, sleep_fn=sleep_fn)
            elapsed = time.monotonic() - began
            waited += elapsed
            with _lock:
                if _budget is budget and isinstance(budget, pace.Governor):
                    budget.window.aside += elapsed
            continue
        if wait > 0:
            began = time.monotonic()
            _sleep_interruptible(wait, stop, sleep_fn=sleep_fn)
            elapsed = time.monotonic() - began
            waited += elapsed
            with _lock:
                if _budget is budget and isinstance(budget, pace.Governor):
                    budget.window.held += elapsed
        return waited, why


def charge(db_path: Path | str, stop: Callable[[], bool] | threading.Event | None = None) -> None:
    """Called from a paced connection's progress handler: pay for what this
    thread read and wrote since the last look, waiting if the budget says so,
    and wait while the whole server is strained (:func:`wait_for_calm`).
    ``stop()`` returning True (or a set ``threading.Event``) ends a wait early."""
    global _slept, _warned
    tid = threading.get_native_id()
    now = time.monotonic()
    with _lock:
        last = _seen.get(tid)
    if last is not None and now - last[0] < CHECK_SECONDS:
        return
    io = _io_so_far(tid)
    if io is None:
        with _lock:
            warned = _warned
            _warned = True
        if not warned:
            log.warning("This kernel does not count I/O per thread: index work falls back to its batches' pace")
        wait_for_calm(stop)
        return
    files = pace.file_reads()
    cost = 0
    moved = (0, 0)
    with _lock:
        last = _seen.get(tid)
        _seen[tid] = (now, io, files)
        _prune_threads_locked(now)
        if last is not None:
            moved = _moved(last[1], io, files - last[2])
            cost = moved[0] + WRITE_WEIGHT * moved[1]
            _note_locked(*moved, now)
    if moved[0] > 0 and _share(Path(db_path)):
        pace.note_share_reads(moved[0])
    if cost > 0:
        waited, why = _spend_budget(Path(db_path), cost, stop)
        if waited > 0:
            with _lock:
                _slept += waited
            _noted_wait(waited, why)
    began = time.monotonic()
    wait_for_calm(stop)
    _noted_wait(time.monotonic() - began, "strain")


def _noted_wait(seconds: float, why: str) -> None:
    """Remember this thread's wait for the heartbeat (:func:`thread_waits`)."""
    if seconds < 0.01:
        return
    ident = threading.get_ident()
    now_wall = time.time()
    now_mono = time.monotonic()
    with _lock:
        q = _waits.setdefault(ident, collections.deque(maxlen=2_000))
        q.append((now_wall, seconds, why))
        _prune_threads_locked(now_mono)


def thread_waits(now: float | None = None) -> dict[str, dict]:
    """Per thread (ident, as text), how long its index work waited to stay
    gentle in the last ``WAIT_WINDOW`` seconds and the main reason: 'aside'
    (another program reads the index's drive), 'strain' (the whole server is
    struggling) or 'pace' (the drive is at its busy target). For the heartbeat,
    which says it rather than "still on ..." (job 32, 2026-12-17)."""
    now = time.time() if now is None else now
    out: dict[str, dict] = {}
    with _lock:
        _prune_threads_locked(time.monotonic(), force=True)
        items = [(t, list(q)) for t, q in _waits.items()]
    for t, entries in items:
        recent = [(s, why) for end, s, why in entries if now - end <= WAIT_WINDOW]
        if not recent:
            continue
        by: dict[str, float] = collections.defaultdict(float)
        for s, why in recent:
            by[why] += s
        out[str(t)] = {"waited": sum(by.values()), "why": max(by, key=by.__getitem__)}
    return out


def wait_for_calm(stop: Callable[[], bool] | threading.Event | None = None, force: bool = False) -> None:
    """Wait while the whole server is strained: programs stalled on the disks
    or on memory (:func:`pace.host_strain`), whatever the cause (a parity
    update, the share layer, another container). Looked at once every
    ``STRAIN_CHECK_SECONDS`` at most; a wait ends once the strain has fallen
    below half its limit, or when ``stop`` says so. Also called before a
    step SQLite cannot pause, so it never starts while the server struggles."""
    global _strain_seen, _slept, _calm_wait
    now = time.monotonic()
    with _lock:
        if not force and now - _strain_seen < STRAIN_CHECK_SECONDS:
            return
        _strain_seen = now
    strain = pace.host_strain()
    if not pace.strained(strain):
        return
    log.warning("The server is struggling (%s): index work waits until it calms down", pace.describe_strain(strain))
    began = time.monotonic()
    try:
        while pace.strained(strain, calm=True):
            with _lock:
                _calm_wait = (began, pace.describe_strain(strain))
            if _is_stopped(stop):
                break
            _sleep_interruptible(STRAIN_WAIT_SECONDS, stop)
            if _is_stopped(stop):
                break
            strain = pace.host_strain()
    finally:
        with _lock:
            _calm_wait = None
    waited = time.monotonic() - began
    with _lock:
        _slept += waited
    log.warning("The server is calm again after %s: index work goes on", pace.fmt_seconds(waited))


def slept() -> float:
    with _lock:
        return _slept


def _note_locked(read: int, written: int, now: float) -> None:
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
    with _lock:
        samples = list(_samples)
        read = _read
        written = _written
        slept_total = _slept
        wait = _calm_wait
    rate = None
    recent = [s for s in samples if now - s[0] <= 75]
    if len(recent) >= 2 and recent[-1][0] > recent[0][0]:
        rate = (recent[-1][1] - recent[0][1]) / (now - recent[0][0])
    elif samples and now - samples[-1][0] > 75:
        rate = 0.0
    return {"read": read, "written": written, "rate": rate, "slept": slept_total,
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
    global _budget, _slept, _strain_seen, _read, _written, _calm_wait, _via_share, _last_prune, _warned
    with _lock:
        _budget, _slept, _strain_seen, _read, _written, _calm_wait = None, 0.0, -1e9, 0, 0, None
        _via_share = None
        _last_prune = 0.0
        _warned = False
        pace._share_reads = 0
        _seen.clear()
        _waits.clear()
        _samples.clear()
