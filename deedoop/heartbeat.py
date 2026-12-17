"""Progress lines and heartbeats in a job's log.

A phase on a big disk, the duplicate groups after a Change or a wait for the
database can run for hours. The status card moves all along, but the log
said nothing between a phase's first and last line, so from the log alone
(or the container log) deedoop looked stuck. The :class:`Watcher` looks at
the job's progress about once a second, in the web process, and writes:

* a **progress line** for each disk (or the job's current step) once it has
  run a minute, then every few minutes, only when something moved: how far,
  how fast, the time left (the elapsed-time rule of ``control._eta``) and
  the current file;
* a **heartbeat** when nothing moved for a while (2 and 5 minutes, then
  every 5), saying why when deedoop knows: one big file, a database query
  still running, a wait for the index write lock, a disk left to another
  program, the search for the files to read;
* a **warning** once when a step runs three times as long as the last time
  (and at least 10 minutes), and once after 30 minutes without progress,
  when ``on_stall`` also writes the job's Python stack to the container log.

Progress lines and heartbeats have their own level, ``progress``: the /log
page can hide them, and the index keeps a job's first and latest ones
(``db.PROGRESS_KEEP_FIRST``/``LAST``). The ``log_detail`` setting picks how
often (:data:`CADENCES`); a job's lines are capped at :data:`RATE_PER_MINUTE`
whatever the number of disks. Nothing here holds more than step names,
counts, times and the paths the scan log already shows (SC8).
"""

from __future__ import annotations

import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from . import indexpace
from .control import Status, _eta, fmt_bytes, fmt_seconds, phase_name, running_pct


@dataclass(frozen=True)
class Cadence:
    first: float              # the first progress line after this many seconds ...
    every: float              # ... then one every this many, when something moved
    beats: tuple[float, ...]  # heartbeats after this long without progress ...
    beat_every: float         # ... then one every this many


CADENCES = {
    # 2026-12-13: a heartbeat every 15 minutes left the log silent long
    # enough to wonder whether deedoop had frozen, so a quiet step is mentioned
    # again on the progress lines' own rhythm, for as long as it stays quiet.
    # One short line per disk; it costs nothing to read and one row to keep.
    "quiet": Cadence(first=900, every=900, beats=(300, 900), beat_every=900),
    "normal": Cadence(first=60, every=300, beats=(120, 300), beat_every=300),
    "detailed": Cadence(first=60, every=60, beats=(60,), beat_every=60),
}
LOG_DETAILS = tuple(CADENCES)
GENTLE_SHOWN_SECONDS = 60.0  # index waits in the last five minutes worth naming in a heartbeat
DEFAULT_DETAIL = "normal"

SLOW_FACTOR = 3.0        # a step this many times slower than the last time ...
SLOW_MIN_SECONDS = 600   # ... and running at least this long gets a warning
STALL_SECONDS = 1800     # no progress this long: a warning and the stack in the container log
RATE_PER_MINUTE = 30     # progress lines and heartbeats of a job, at most, per minute
ASIDE_RECENT = 5.0       # a disk that stepped aside this recently is still waiting for another program
QUIET_PHASES = ("", "starting", "done")


def step_key(phase: str, step: str) -> str:
    """A step's name without its counts, to match it with the last run's."""
    return f"{phase}:{re.sub(r'[0-9][0-9,.]*', '#', step or '')}"


@dataclass
class _Track:
    started: float
    moved: float
    sig: tuple
    line: float | None = None
    beats: int = 0
    slow: bool = False
    stall: bool = False


@dataclass
class _Subject:
    """One thing that should keep moving: a disk in its phase, or the job's step."""
    name: str            # how lines start: "disk1: Full hashing" or "Building duplicate groups › exact copies"
    sig: tuple           # what changes when there is progress
    elapsed: float       # working time in it so far (pauses left out)
    last_took: float     # how long it took the last time, 0 when unknown
    progress: str        # the progress line's numbers ("" when there is nothing to count)
    current: str         # the file it is on
    on_file: float       # ... for this long
    threads: tuple[str, ...]  # its threads, for the database activity ("" any)
    aside: bool = False
    finding: bool = False
    folder: bool = False  # ``current`` is a folder being walked, not a file being read


class Watcher:
    def __init__(self, status: Status, detail: str = DEFAULT_DETAIL, last: dict | None = None,
                 on_stall: Callable[[], None] | None = None, clock: Callable[[], float] = time.time):
        self.status = status
        self.cadence = CADENCES.get(detail, CADENCES[DEFAULT_DETAIL])
        self.last = last or {}
        self.on_stall = on_stall
        self.clock = clock
        self.tracks: dict[str, _Track] = {}
        self._tokens, self._filled = float(RATE_PER_MINUTE), clock()

    # -- the rules ---------------------------------------------------------------

    def tick(self) -> None:
        now = self.clock()
        snap = self.status.snapshot()
        subjects = self._subjects(snap, now) if snap and snap.get("phase") not in QUIET_PHASES else {}
        for key in list(self.tracks):
            if key not in subjects:
                del self.tracks[key]
        paused = bool(snap.get("paused_since")) if snap else False
        for key, s in subjects.items():
            t = self.tracks.get(key)
            if t is None:
                t = self.tracks[key] = _Track(started=now, moved=now, sig=s.sig)
            if paused:  # a pause is not silence: the clocks start again on Resume
                t.moved = now
                continue
            if s.sig != t.sig:
                t.sig, t.moved, t.beats = s.sig, now, 0
            self._progress(t, s, now)
            self._heartbeat(t, s, snap, now)
            self._slow(t, s)

    def _progress(self, t: _Track, s: _Subject, now: float) -> None:
        if not s.progress:
            return
        since = t.line if t.line is not None else t.started
        due = self.cadence.first if t.line is None else self.cadence.every
        if now - since >= due and t.moved > since and self._take(now):
            t.line = now
            self.status.log("progress", f"{s.name} {s.progress}" + (f", now {s.current}" if s.current else ""))

    def _heartbeat(self, t: _Track, s: _Subject, snap: dict, now: float) -> None:
        quiet = now - t.moved
        beats = self.cadence.beats
        n = t.beats
        due = beats[n] if n < len(beats) else beats[-1] + (n - len(beats) + 1) * self.cadence.beat_every
        if quiet >= due and self._take(now):
            t.beats += 1
            self.status.log("progress", f"{s.name}: {self._why(s, snap, now, quiet)}")
        if quiet >= STALL_SECONDS and not t.stall and not s.aside:
            t.stall = True
            self.status.log("warn", f"{s.name}: no progress for {fmt_seconds(quiet)}. What deedoop was doing is "
                                    "in the container log, for a bug report")
            if self.on_stall is not None:
                self.on_stall()

    def _slow(self, t: _Track, s: _Subject) -> None:
        if t.slow or not s.last_took or s.elapsed < max(SLOW_MIN_SECONDS, SLOW_FACTOR * s.last_took):
            return
        t.slow = True
        self.status.log("warn", f"{s.name} has run {fmt_seconds(s.elapsed)}; the last time it took "
                                f"{fmt_seconds(s.last_took)}")

    def _take(self, now: float) -> bool:
        """The job's budget of lines (a token bucket): a scan of 20 disks stays readable."""
        self._tokens = min(float(RATE_PER_MINUTE), self._tokens + (now - self._filled) * RATE_PER_MINUTE / 60)
        self._filled = now
        if self._tokens < 1:
            return False
        self._tokens -= 1
        return True

    @staticmethod
    def _why(s: _Subject, snap: dict, now: float, quiet: float) -> str:
        """What a quiet subject is doing, as far as deedoop can tell."""
        act = snap.get("db") or {}

        def mine(m: dict[str, float]) -> list[float]:
            return [v for k, v in m.items() if not s.threads or k in s.threads]
        waits, queries = mine(act.get("waits") or {}), mine(act.get("queries") or {})
        gentle = Watcher._gentle(s, act.get("paced") or {})
        if s.aside:
            return f"paused while another program reads this disk (no progress for {fmt_seconds(quiet)})"
        if waits:
            return (f"waiting for the index write lock for {fmt_seconds(now - min(waits))}: another part of "
                    "deedoop is writing to the index")
        if s.finding:
            return f"still looking through the index for the files to read ({fmt_seconds(s.elapsed)} so far){gentle}"
        if s.current and s.on_file >= 60:
            if s.folder:
                return f"still in the folder {s.current} ({fmt_seconds(s.on_file)} in it so far){gentle}"
            return f"still on {s.current} ({fmt_seconds(s.on_file)} on this file){gentle}"
        if queries:
            return f"a database query has been running for {fmt_seconds(now - min(queries))}{gentle}"
        return f"still working, no progress for {fmt_seconds(quiet)}{gentle}"

    @staticmethod
    def _gentle(s: _Subject, paced: dict[str, dict]) -> str:
        """"; slowed down to stay gentle: ..." when the subject's index work
        spent a good part of the last minutes waiting (indexpace.thread_waits).
        Job 32 (2026-12-17) showed "still on ..." for hours while its index
        reads were stepping aside: the log has to say so."""
        if not s.threads:
            return ""
        got = [paced[t] for t in s.threads if t in paced]
        waited = sum(g["waited"] for g in got)
        if waited < GENTLE_SHOWN_SECONDS:
            return ""
        why = max(got, key=lambda g: g["waited"])["why"]
        reason = {"aside": "another program was reading the disk the index is on",
                  "strain": "the server was struggling",
                  }.get(why, "the disk the index is on was at its busy target")
        return (f"; its index reads waited {fmt_seconds(waited)} of the last "
                f"{fmt_seconds(indexpace.WAIT_WINDOW)} to stay gentle ({reason})")

    # -- what to watch -------------------------------------------------------------

    def _subjects(self, snap: dict, now: float) -> dict[str, _Subject]:
        active = snap.get("active", 0.0)
        paused = bool(snap.get("paused_since"))
        out: dict[str, _Subject] = {}
        if snap.get("per_disk"):
            last_disks = self.last.get("disk_times") or {}
            last_phases = self.last.get("phase_times") or {}
            for name, d in (snap.get("disks") or {}).items():
                thread = (str(d["thread"]),) if d.get("thread") else ()
                if d.get("busy") and d.get("phase"):
                    phase = d["phase"]
                    elapsed = active - d.get("phase_active", active)
                    took = (last_disks.get(name) or {}).get(phase) or last_phases.get(phase) or 0.0
                    out[f"{name}:{phase}"] = _Subject(
                        name=f"{name}: {phase_name(phase)}", sig=_disk_sig(d), elapsed=elapsed, last_took=took,
                        progress=_disk_progress(d, elapsed, paused), current=d.get("current") or "",
                        on_file=active - d.get("current_since", active) if d.get("current") else 0.0,
                        threads=thread, aside=now - (d.get("aside_seen") or 0) < ASIDE_RECENT,
                        folder=phase == "walk")
                elif d.get("finding"):
                    out[f"{name}:finding:{d['finding']}"] = _Subject(
                        name=f"{name}: {phase_name(d['finding'])}", sig=(), last_took=0.0, progress="", current="",
                        elapsed=active - d.get("finding_since", active), on_file=0.0, threads=thread, finding=True)
            return out
        phase, step = snap.get("phase") or "", snap.get("step") or ""
        disks = (snap.get("disks") or {}).values()
        if step:
            elapsed = active - snap.get("step_active", active)
            took = (self.last.get("step_times") or {}).get(step_key(phase, step)) or 0.0
        else:
            elapsed = active - snap.get("phase_active", active)
            took = (self.last.get("phase_times") or {}).get(phase) or 0.0
        sig = (snap.get("done"), snap.get("todo"), snap.get("current"),
               *((d.get("done_files", 0), d.get("done_bytes", 0), d.get("walked", 0), d.get("current")) for d in disks))
        current = snap.get("current") or next((d.get("current") for d in disks if d.get("current")), "") or ""
        out[f"job:{step_key(phase, step)}"] = _Subject(
            name=phase_name(phase) + (f" › {step}" if step else ""), sig=sig, elapsed=elapsed, last_took=took,
            progress=_job_progress(snap, elapsed, paused), current=current, on_file=0.0, threads=())
        return out


def _disk_sig(d: dict) -> tuple:
    return (d.get("done_files", 0), d.get("done_bytes", 0), d.get("walked", 0), d.get("walked_dirs", 0),
            d.get("current"))


def _rate(files: float, size: float, by_bytes: bool) -> str:
    if by_bytes and size:
        return f"{fmt_bytes(size)}/s"
    return f"{files:,.0f} files/s" if files >= 1 else ""


def _disk_progress(d: dict, elapsed: float, paused: bool) -> str:
    """'41.2% (812,345 of 1,970,000 files, 1.2 TB of 2.9 TB), 38.0 MB/s, about 3 h 10 min left'."""
    if d.get("phase") == "walk":
        return (f"{d.get('walked', 0):,} files ({fmt_bytes(d.get('walked_bytes', 0))}) in "
                f"{d.get('walked_dirs', 0):,} folders so far")
    files, todo_files = d.get("done_files", 0), d.get("todo_files", 0)
    size, todo_bytes = d.get("done_bytes", 0), d.get("todo_bytes", 0)
    done, todo = (size, todo_bytes) if todo_bytes else (files, todo_files)
    if not todo:
        return ""
    counts = [f"{files:,} of {todo_files:,} files"] if todo_files else []
    if todo_bytes:
        counts.append(f"{fmt_bytes(size)} of {fmt_bytes(todo_bytes)}")
    bits = [f"{running_pct(done, todo):.1f}% ({', '.join(counts)})"]
    if rate := _rate(d.get("rate_files", 0.0), d.get("rate_bytes", 0.0), bool(todo_bytes)):
        bits.append(rate)
    if eta := _eta(done, todo, elapsed, paused)[0]:
        bits.append(eta)
    return ", ".join(bits)


def _job_progress(snap: dict, elapsed: float, paused: bool) -> str:
    """A step of the whole job: the duplicate groups, a Change's files, a single-disk phase."""
    disks = (snap.get("disks") or {}).values()
    if snap.get("phase") == "walk":
        return (f"{sum(d.get('walked', 0) for d in disks):,} files in "
                f"{sum(d.get('walked_dirs', 0) for d in disks):,} folders so far")
    todo_bytes = sum(d.get("todo_bytes", 0) for d in disks)
    todo_files = sum(d.get("todo_files", 0) for d in disks)
    if todo_bytes:
        done, todo = sum(d.get("done_bytes", 0) for d in disks), todo_bytes
        counts = f"{fmt_bytes(done)} of {fmt_bytes(todo)}"
    elif todo_files:
        done, todo = sum(d.get("done_files", 0) for d in disks), todo_files
        counts = f"{done:,} of {todo:,} files"
    else:
        done, todo = snap.get("done") or 0, snap.get("todo") or 0
        unit: Any = snap.get("unit") or "files"
        counts = "" if unit == "steps" else f"{done:,} of {todo:,} {unit}"
    if not todo:
        return ""
    bits = [f"{running_pct(done, todo):.1f}%" + (f" ({counts})" if counts else "")]
    counted_files = todo_bytes or todo_files or (snap.get("unit") or "files") == "files"
    if counted_files and (rate := _rate(snap.get("rate_files", 0.0), snap.get("rate_bytes", 0.0), bool(todo_bytes))):
        bits.append(rate)
    if eta := _eta(done, todo, elapsed, paused)[0]:
        bits.append(eta)
    return ", ".join(bits)


# -- work outside a job -----------------------------------------------------------------------
#
# Upgrading the database at start-up, folding a large write-ahead log and
# compacting the index are single long SQLite statements, outside any job:
# they logged a line when they began and one when they ended, with nothing in
# between for minutes or hours. ``ticking`` runs beside such a step and says
# it is still at work (the container log and the "deedoop itself" log, see
# applog.py) on the heartbeats' schedule.

TICKS = CADENCES[DEFAULT_DETAIL].beats
TICK_EVERY = CADENCES[DEFAULT_DETAIL].beat_every


class ticking:  # noqa: N801 - used as a context manager, like contextlib's
    """``with ticking(log, "Compacting the index", detail=fn):`` logs
    "Compacting the index: still working (5 min so far, <detail>)" after 2
    and 5 minutes, then every 5, until the block ends. ``detail()``
    adds what can be told about the work (bytes written so far, say)."""

    def __init__(self, log, what: str, detail: Callable[[], str] | None = None,
                 ticks: tuple[float, ...] = TICKS, every: float = TICK_EVERY) -> None:
        self.log, self.what, self.detail, self.ticks, self.every = log, what, detail, ticks, every
        self._done = threading.Event()
        self._thread = threading.Thread(target=self._run, name="deedoop-ticking", daemon=True)

    def __enter__(self) -> ticking:
        self._started = time.monotonic()
        self._thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self._done.set()
        self._thread.join(1)

    def _run(self) -> None:
        n = 0
        while True:
            due = self.ticks[n] if n < len(self.ticks) else self.ticks[-1] + (n - len(self.ticks) + 1) * self.every
            if self._done.wait(max(0.0, self._started + due - time.monotonic())):
                return
            n += 1
            extra = ""
            if self.detail is not None:
                try:
                    extra = self.detail()
                except Exception:  # noqa: BLE001 - a detail is a nicety
                    extra = ""
            self.log.info("%s: still working (%s so far%s)", self.what,
                          fmt_seconds(time.monotonic() - self._started), f", {extra}" if extra else "")
