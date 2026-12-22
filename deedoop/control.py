"""Pause/stop control and live progress shared by the worker and the web UI."""

from __future__ import annotations

import collections
import copy
import logging
import math
import re
import threading
import time
from typing import Any

LOG_LIMIT = 1000            # scan log entries kept per job; more are counted, not kept ...
WARN_LIMIT = 4000           # ... except warnings and errors, kept up to this many lines in all,
                            # so one near the end of a scan of several days is still there (issue #91)
PROGRESS_LIMIT = 20000      # progress lines kept in memory per job (the index keeps its first and latest)
LOG_MESSAGE_MAX = 500
LEVELS = ("info", "progress", "warn", "error")
STEP_LOG_SECONDS = 1.0      # a step of a whole-job phase that took this long gets a line with its time
ASIDE_GAP = 5.0             # seconds between two looks of a disk that is still stepping aside
job_log = logging.getLogger("deedoop.job")
RATE_WINDOW = 10.0          # seconds of samples behind the live files/s and MB/s


class Stopped(Exception):
    """Raised inside a job when the user stopped it or the schedule window ended."""


class JobProblem(Exception):
    """A job cannot run for a reason the user can fix (nothing selected, say).
    The worker records it as a failure with this message alone, no traceback,
    so the dashboard can show it as it is."""


class Control:
    """Pause and stop switches for a job. With a multiprocessing context the
    switches are shared with the job's own process (``worker.py`` runs jobs
    there, so a scan never slows the web pages down)."""

    def __init__(self, ctx: Any = None) -> None:
        make = ctx.Event if ctx is not None else threading.Event
        self._running = make()
        self._running.set()
        self._stop = make()
        self._reason = ctx.Array("c", 128) if ctx is not None else None
        self._local_reason = ""

    @property
    def stop_reason(self) -> str:
        return self._reason.value.decode("utf-8", "replace") if self._reason is not None else self._local_reason

    @property
    def paused(self) -> bool:
        return not self._running.is_set()

    def pause(self) -> None:
        self._running.clear()

    def resume(self) -> None:
        self._running.set()

    def stop(self, reason: str = "stopped") -> None:
        if self._reason is not None:
            self._reason.value = reason.encode()[:127]
        else:
            self._local_reason = reason
        self._stop.set()
        self._running.set()

    @property
    def stopping(self) -> bool:
        return self._stop.is_set()

    def checkpoint(self) -> None:
        """Block while paused; raise :class:`Stopped` if a stop was requested."""
        if self._stop.is_set():
            raise Stopped(self.stop_reason)
        while not self._running.wait(0.5):
            if self._stop.is_set():
                raise Stopped(self.stop_reason)
        if self._stop.is_set():
            raise Stopped(self.stop_reason)


class Status:
    """Thread-safe progress tree, e.g.::

        {"job": 3, "phase": "hash_full", "disks": {"disk1": {...}}}

    It also keeps time: when the job and the current phase started, and how
    long the job was paused, so that an ETA counts working time only. And it
    collects the scan log, which the worker writes to the database.
    """

    def __init__(self, echo: bool = False) -> None:
        """``echo``: also write each line to the container log (the
        ``deedoop.job`` logger). Only one copy of a job's status echoes: the
        job's own process does, the web process's mirror of it does not."""
        self._lock = threading.Lock()
        self._data: dict[str, Any] = {}
        self._log: list[tuple[float, str, str]] = []
        self._progress_lines = 0
        self.echo = echo
        self._flushed = 0
        self._samples: collections.deque[tuple[float, str, int, int]] = collections.deque(maxlen=64)
        self._disk_samples: dict[str, collections.deque[tuple[float, str, int, int]]] = {}

    # -- progress -----------------------------------------------------------

    def reset(self, prior: dict[str, Any] | None = None, **kw: Any) -> None:
        with self._lock:
            now = time.time()
            carried = _carry_over(prior) if isinstance(prior, dict) and prior else {}
            prior_active = carried.get("prior_active", 0.0)
            self._data = {"disks": {}, "started": now, "paused_total": 0.0, "paused_since": None,
                          "phase_started": now, "phase_active": prior_active, "log_dropped": 0,
                          **carried, **kw}
            self._log, self._flushed, self._progress_lines = [], 0, 0
            self._samples.clear()
            self._disk_samples.clear()

    def _active(self, now: float) -> float:
        d = self._data
        paused = d.get("paused_total", 0.0) + (now - d["paused_since"] if d.get("paused_since") else 0.0)
        return max(0.0, now - d.get("started", now) - paused) + d.get("prior_active", 0.0)

    def set(self, **kw: Any) -> None:
        with self._lock:
            phase = kw.get("phase")
            if self._data.get("per_disk"):
                # The scan's job queue: every disk is in a phase of its own and
                # keeps its own times (see disk_phase). The scan-wide phase is
                # only the earliest one a disk still has to do.
                if phase is not None and phase != self._data.get("phase") and not kw.get("per_disk", True):
                    now = time.time()
                    if phase != "done":
                        self._add_log(now, "info", f"{phase_name(phase)}")
                    kw = {**kw, "phase_started": now, "phase_active": self._active(now)}
                    for d in self._data.get("disks", {}).values():  # the disks' own phases are over
                        for k in ("todo_files", "todo_bytes", "done_files", "done_bytes", "busy", "phase"):
                            d.pop(k, None)
                self._data.update(kw)
                return
            changing = phase is not None and phase != self._data.get("phase") and bool(self._data)
            if self._data and ("step" in kw or changing):
                self._step(time.time(), kw.get("step", ""))
            if changing:
                now = time.time()
                prev, began = self._data.get("phase"), self._data.get("phase_active", 0.0)
                if prev and prev != "starting":
                    took = self._active(now) - began
                    self._add_log(now, "info", f"{phase_name(prev)}: finished in {fmt_seconds(took)}")
                    # Kept with the job, so the next scan can say how long this phase took last time.
                    times = self._data.setdefault("phase_times", {})
                    times[prev] = round(times.get(prev, 0.0) + took, 1)
                if phase != "done":
                    self._add_log(now, "info", f"{phase_name(phase)}")
                kw = {**kw, "phase_started": now, "phase_active": self._active(now)}
                for d in self._data.get("disks", {}).values():  # the last phase's counts are not this one's
                    for k in ("todo_files", "todo_bytes", "done_files", "done_bytes"):
                        d.pop(k, None)
                # nor its step and count (a phase run for the whole scan, such as finding similar photos)
                kw = {"step": "", "todo": 0, "done": 0, "unit": "", "current": "", **kw}
            self._data.update(kw)

    def _step(self, now: float, new: str) -> None:
        """A whole-job phase moves on to another step (``set(step=...)``):
        the one that ends gets a line with its time, kept for the next run."""
        old = self._data.get("step") or ""
        if new == old:
            return
        if old:
            phase = self._data.get("phase") or ""
            took = self._active(now) - self._data.get("step_active", 0.0)
            key = f"{phase}:{re.sub(r'[0-9][0-9,.]*', '#', old)}"  # heartbeat.step_key
            times = self._data.setdefault("step_times", {})
            times[key] = round(times.get(key, 0.0) + took, 1)
            if took >= STEP_LOG_SECONDS:
                self._add_log(now, "info", f"{phase_name(phase)} › {old}: {fmt_seconds(took)}")
        if new:
            self._data["step_active"] = self._active(now)

    def note(self, **kw: Any) -> None:
        """Top-level values that are not progress (the database activity for the heartbeat)."""
        with self._lock:
            if self._data:
                self._data.update(kw)

    def aside(self, name: str) -> None:
        """The disk's reader is waiting for another program to leave the drive
        (called about once a second while it waits, see pace.Governor)."""
        with self._lock:
            d = self._data.setdefault("disks", {}).setdefault(name, {})
            now, last = time.time(), d.get("aside_seen")
            if last and now - last < ASIDE_GAP:
                d["aside_total"] = d.get("aside_total", 0.0) + now - last
            d["aside_seen"] = now

    def disk(self, name: str, **kw: Any) -> None:
        with self._lock:
            d = self._data.setdefault("disks", {}).setdefault(name, {})
            if kw.get("current") and kw["current"] != d.get("current") and self._data.get("started"):
                d["current_since"] = self._active(time.time())  # "this file for 2 min" on a long one
            d.update(kw)

    def disk_finding(self, name: str, phase: str, phase_no: int) -> None:
        """A disk looks through the index for the files its next phase reads.
        On a big index that can take minutes, so it shows as work, with a clock."""
        with self._lock:
            d = self._data.setdefault("disks", {}).setdefault(name, {})
            d.update(state="finding files to read", finding=phase, finding_no=phase_no,
                     finding_since=self._active(time.time()), busy=False, current="")

    def disk_phase(self, name: str, phase: str, **kw: Any) -> None:
        """A disk starts a phase of its own (the scan's job queue, see
        ``engine.run_queue``): its counters and its clock start again."""
        with self._lock:
            now = time.time()
            d = self._data.setdefault("disks", {}).setdefault(name, {})
            for k in ("todo_files", "todo_bytes", "done_files", "done_bytes", "aside_total", "aside_seen"):
                d.pop(k, None)
            d.update(phase=phase, phase_active=self._active(now), busy=True, current="", finding="", **kw)
            self._disk_samples.pop(name, None)

    def disk_phase_done(self, name: str) -> float:
        """The disk finished its phase: log how long it took and keep the time
        for the next scan's estimate (``phase_times`` holds the slowest disk)."""
        with self._lock:
            now = time.time()
            d = self._data.setdefault("disks", {}).setdefault(name, {})
            phase = d.get("phase") or ""
            took = max(0.0, self._active(now) - d.get("phase_active", 0.0))
            d["busy"] = False
            times = self._data.setdefault("disk_times", {}).setdefault(name, {})
            times[phase] = round(times.get(phase, 0.0) + took, 1)
            slowest = max(t.get(phase, 0.0) for t in self._data["disk_times"].values())
            self._data.setdefault("phase_times", {})[phase] = slowest
            aside = d.get("aside_total", 0.0)
            self._add_log(now, "info", f"{name}: {phase_name(phase)} finished in {fmt_seconds(took)}" + (
                f" ({fmt_seconds(aside)} of it waiting for other programs to leave the disk)" if aside >= 60 else ""))
            return took

    def disk_empty(self, name: str, phase: str) -> None:
        """The disk had nothing for this phase (no archives, no photos): the
        stage table shows it as such, not as waiting."""
        with self._lock:
            d = self._data.setdefault("disks", {}).setdefault(name, {})
            if phase not in d.setdefault("empty", []):
                d["empty"].append(phase)

    def add(self, name: str, key: str, n: int) -> None:
        with self._lock:
            d = self._data.setdefault("disks", {}).setdefault(name, {})
            d[key] = d.get(key, 0) + n

    def paused(self, on: bool) -> None:
        """The job was paused (by the user or the schedule) or resumed."""
        with self._lock:
            if not self._data:
                return
            now, since = time.time(), self._data.get("paused_since")
            if on and not since:
                self._data["paused_since"] = now
            elif not on and since:
                self._data["paused_total"] = self._data.get("paused_total", 0.0) + now - since
                self._data["paused_since"] = None

    # -- a job in its own process (worker.py) ---------------------------------------

    def value(self, key: str) -> Any:
        """One top-level value, without copying the whole tree."""
        with self._lock:
            return self._data.get(key)

    def raw(self) -> dict[str, Any]:
        """The progress tree as it is, for the web process's copy."""
        with self._lock:
            return copy.deepcopy(self._data)

    def log_since(self, n: int) -> tuple[list[tuple[float, str, str]], int]:
        """Log lines added after the first ``n``, and the new count."""
        with self._lock:
            return list(self._log[n:]), len(self._log)

    def mirror(self, data: dict[str, Any], lines: list[tuple[float, str, str]]) -> None:
        """Take the progress and new log lines sent by the job's process."""
        with self._lock:
            if data:
                self._data = data
            for at, level, message in lines:
                self._add_log(at, level, message, echo=False)  # the job's process wrote them to the container log

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            snap = copy.deepcopy(self._data)
            if snap:
                now = time.time()
                snap["active"] = self._active(now)
                if snap.get("per_disk"):
                    snap["rate_files"], snap["rate_bytes"] = self._disk_rates(snap, now)
                else:
                    snap["rate_files"], snap["rate_bytes"] = self._rates(snap, now)
            return snap

    def _disk_rates(self, snap: dict[str, Any], now: float) -> tuple[float, float]:
        """Each busy disk's speed in its own phase (written into its row), and
        the sums for the whole scan."""
        total_files = total_bytes = 0.0
        for name, d in (snap.get("disks") or {}).items():
            if not d.get("busy"):
                d["rate_files"] = d["rate_bytes"] = 0.0
                continue
            phase = d.get("phase") or ""
            if phase == "walk":
                files, size = d.get("walked", 0), d.get("walked_bytes", 0)
            else:
                files, size = d.get("done_files", 0), d.get("done_bytes", 0)
            s = self._disk_samples.setdefault(name, collections.deque(maxlen=64))
            d["rate_files"], d["rate_bytes"] = _rate(s, phase, files, size, now, bool(snap.get("paused_since")))
            total_files += d["rate_files"]
            total_bytes += d["rate_bytes"]
        return total_files, total_bytes

    def _rates(self, snap: dict[str, Any], now: float) -> tuple[float, float]:
        """Files and bytes per second in the current phase over the last
        :data:`RATE_WINDOW` seconds, so the dashboard shows the speed now,
        not the average since the phase began. 0 while paused."""
        phase = snap.get("phase") or ""
        disks = (snap.get("disks") or {}).values()
        if phase == "walk":
            files = sum(d.get("walked", 0) for d in disks)
            size = sum(d.get("walked_bytes", 0) for d in disks)
        else:
            files = sum(d.get("done_files", 0) for d in disks) or (snap.get("done") or 0)
            size = sum(d.get("done_bytes", 0) for d in disks)
        return _rate(self._samples, phase, files, size, now, bool(snap.get("paused_since")))

    def clear(self) -> None:
        with self._lock:
            self._data = {}

    # -- scan log -----------------------------------------------------------

    def log(self, level: str, message: str, echo: bool = True) -> None:
        """Add a line to the job's scan log: ``info``, ``progress``, ``warn``
        or ``error``. ``echo=False``: it is in the container log already (a
        warning from Python logging, see worker.JobLogHandler)."""
        with self._lock:
            if self._data:
                self._add_log(time.time(), level, message, echo)

    def _add_log(self, now: float, level: str, message: str, echo: bool = True) -> None:
        level = level if level in LEVELS else "warn" if level == "warning" else "info"
        if level == "progress":
            if self._progress_lines >= PROGRESS_LIMIT:
                return  # the oldest are trimmed from the index anyway
        elif len(self._log) - self._progress_lines >= (LOG_LIMIT if level == "info" else WARN_LIMIT):
            self._data["log_dropped"] = self._data.get("log_dropped", 0) + 1
            return
        # One line, no control characters (a file name may hold a line break).
        text = "".join(ch if ch.isprintable() else "?" for ch in " ".join(str(message).split()))[:LOG_MESSAGE_MAX]
        self._progress_lines += level == "progress"
        self._log.append((now, level, text))
        if echo and self.echo:
            # The container log tells the same story as the /log page.
            job_log.log(logging.ERROR if level == "error" else logging.WARNING if level == "warn" else logging.INFO,
                        "#%s %s", self._data.get("job", "?"), text)

    def recent_log(self, n: int = 8) -> list[tuple[float, str, str]]:
        with self._lock:
            return list(self._log[-n:])

    def drain_log(self) -> list[tuple[float, str, str]]:
        """Lines not yet written to the database."""
        with self._lock:
            out = self._log[self._flushed:]
            self._flushed = len(self._log)
            return out

    def unflush(self, n: int) -> None:
        """The last ``n`` drained lines were not written after all: drain them again."""
        with self._lock:
            self._flushed = max(0, self._flushed - n)


_WALK_KEYS = ("walked", "walked_bytes", "walked_dirs", "new", "changed")


def _carry_over(prior: dict[str, Any]) -> dict[str, Any]:
    """What survives a restart when a job resumes: completed stage timings,
    cumulative working time, and walk totals for disks that finished walking.
    Transient state (busy, current file, failed, empty) is left behind so the
    resumed run starts clean."""
    out: dict[str, Any] = {}
    if isinstance(prior.get("active"), int | float) and prior["active"] > 0:
        out["prior_active"] = float(prior["active"])
    if isinstance(prior.get("log_dropped"), int) and prior["log_dropped"] > 0:
        out["log_dropped"] = prior["log_dropped"]
    disk_times: dict[str, dict[str, float]] = {}
    if isinstance(prior.get("disk_times"), dict):
        for name, phases in prior["disk_times"].items():
            if isinstance(phases, dict):
                clean = {p: float(t) for p, t in phases.items() if isinstance(t, int | float)}
                if clean:
                    disk_times[name] = clean
    if disk_times:
        out["disk_times"] = disk_times
    for key in ("phase_times", "step_times"):
        if isinstance(prior.get(key), dict):
            clean = {k: float(v) for k, v in prior[key].items() if isinstance(v, int | float)}
            if clean:
                out[key] = clean
    disks: dict[str, dict[str, Any]] = {}
    if isinstance(prior.get("disks"), dict):
        for name, d in prior["disks"].items():
            if not isinstance(d, dict) or "walk" not in disk_times.get(name, {}):
                continue  # mid-walk disks re-walk their unfinished folders: don't double-count
            kept = {k: d[k] for k in _WALK_KEYS if isinstance(d.get(k), int | float)}
            if kept:
                disks[name] = kept
    if disks:
        out["disks"] = disks
    return out


def _rate(s: collections.deque, phase: str, files: int, size: int, now: float, paused: bool) -> tuple[float, float]:
    """Files and bytes per second over the last RATE_WINDOW seconds of samples."""
    if s and s[-1][1] != phase:
        s.clear()
    if not s or now - s[-1][0] >= 0.25:
        s.append((now, phase, files, size))
    while len(s) > 2 and now - s[0][0] > RATE_WINDOW:
        s.popleft()
    if paused or len(s) < 2:
        return 0.0, 0.0
    t0, _, f0, b0 = s[0]
    span = now - t0
    if span < 0.5:
        return 0.0, 0.0
    return max(0.0, (files - f0) / span), max(0.0, (size - b0) / span)


PHASE_NAMES = {
    "starting": "Starting", "walk": "Walking folders", "archives": "Opening archives",
    "sidecars": "Reading Takeout JSON", "hash_image": "Reading photos", "hash_similar": "Fingerprinting photos",
    "similar": "Finding similar photos", "metadata": "Reading metadata", "probe": "Reading video and audio headers",
    "hash_stream": "Hashing video and audio streams", "hash_partial": "Quick hashing same-size files",
    "hash_full": "Full hashing likely duplicates", "group": "Building duplicate groups", "done": "Finishing",
    "changes": "Changing files", "undo": "Undoing", "purge": "Emptying the quarantine",
    "fp_audio": "Fingerprinting songs", "fp_video": "Fingerprinting videos",
    "media_pairs": "Finding re-encoded songs and videos", "totals": "Updating the page totals",
}


def phase_name(phase: str) -> str:
    return PHASE_NAMES.get(phase, phase.replace("_", " ").capitalize())


# The scan card's stage table: a short column title and what the stage does
# (shown when the title is hovered or tapped).
STAGES = {
    "walk": ("Walk", "Lists every file and folder on the disk, and notes what is new, changed or gone since the "
                     "last scan."),
    "hash_image": ("Photos", "Reads each photo and hashes only the picture, so copies that differ only in their "
                             "EXIF tags still match."),
    "hash_similar": ("Photo prints", "Makes a small visual fingerprint of each photo, to find resized or "
                                     "recompressed copies."),
    "probe": ("Media info", "Reads video and audio headers (length, codecs, streams) with ffprobe. Nothing is "
                            "decoded."),
    "archives": ("Archives", "Looks inside zip, tar and 7z files and hashes each file in them, without extracting "
                             "anything."),
    "sidecars": ("Takeout JSON", "Reads Google Takeout's .json files and pairs them with their photos."),
    "metadata": ("Metadata", "Reads dates, cameras and tags with ExifTool, for Organize and the file pages."),
    "hash_partial": ("Quick hash", "Hashes a few blocks of each file that has the same size as a file on any disk. "
                                   "It compares across disks, so a disk can get a short catch-up when another "
                                   "disk adds files."),
    "hash_full": ("Full hash", "Reads whole files whose quick hash matched another file, to prove they are exact "
                               "copies. It compares across disks."),
    "hash_stream": ("Streams", "Hashes the audio and video streams, so the same recording with other tags "
                               "matches. It compares across disks."),
    "fp_video": ("Video prints", "Makes a 12-frame fingerprint of each video, to find re-encoded copies."),
    "fp_audio": ("Song prints", "Makes an audio fingerprint of each song, to find re-encoded copies and other "
                                "versions."),
    "group": ("Group", "Builds the duplicate groups and similar pairs from every disk. It starts once every disk "
                       "has finished every stage before it."),
}
# Where Setup turns a stage on or off; the others always run (they are how exact copies are found).
STAGE_SETUP = {
    "hash_image": ("scanner-photo", "the Photos scanner"),
    "hash_similar": ("scanner-photo", "similar photos, on the Photos scanner"),
    "probe": ("scanners", "the Videos and Music scanners"),
    "hash_stream": ("scanners", "the Videos and Music scanners"),
    "archives": ("scanner-archive", "the archive scanner"),
    "sidecars": ("scanner-archive", "the archive scanner"),
    "metadata": ("metadata-switch", "Read dates, cameras and GPS"),
    "fp_video": ("similar-media", "Re-encoded songs and videos"),
    "fp_audio": ("similar-media", "Re-encoded songs and videos"),
}
CROSS_DISK_STAGES = frozenset({"hash_partial", "hash_full", "hash_stream"})  # engine.CROSS_DISK
GROUP_PHASES = ("group", "similar", "media_pairs", "done")  # the scan's last, whole-array stage


def stage_title(phase: str) -> str:
    return STAGES.get(phase, (phase_name(phase), ""))[0]


def stage_grid(live: dict, plan: list[str], views: dict | None = None) -> dict:
    """The scan card's table: one row per disk, one column per stage.

    Read only from the job's progress in memory (nothing from the index), so a
    poll costs the same as before. A cell is ``done`` (with the time the disk
    took), ``none`` (the disk had nothing for it), ``run`` (the disk works on
    it now, with its share done), ``find`` (looking through the index for its
    files), ``failed``, or ``wait``. The last column, Group, is the one stage
    that needs every disk: ``ready`` once a disk is through the others.
    """
    disks: dict = live.get("disks") or {}
    times: dict = live.get("disk_times") or {}
    views = views or {}
    queue = bool(live.get("per_disk"))
    grouping = not queue and (live.get("phase") or "") in GROUP_PHASES
    stages = [{"key": p, "title": stage_title(p), "about": STAGES.get(p, ("", ""))[1],
               "all_disks": p in CROSS_DISK_STAGES, "setup": STAGE_SETUP.get(p)} for p in plan]
    rows = []
    for name in live.get("disks_order") or list(disks):
        d = disks.get(name) or {}
        v = views.get(name) or {}
        took, empty = times.get(name) or {}, set(d.get("empty") or ())
        failed_at = plan[d["pos"]] if d.get("failed") and isinstance(d.get("pos"), int) and d["pos"] < len(plan) else ""
        cells = []
        for p in plan:
            if p == "group":
                if grouping:
                    cell = {"state": "done" if live.get("phase") == "done" else "run", "pct": live.get("pct")}
                elif d.get("failed"):
                    cell = {"state": "wait"}
                else:
                    through = queue and not v.get("busy") and not v.get("finding") and d.get("state") == "finished"
                    cell = {"state": "ready" if through else "wait"}
            elif p == failed_at:
                cell = {"state": "failed"}
            elif v.get("busy") and v.get("phase") == p:
                todo = v.get("todo") or 0
                of = "" if not todo else f"of {fmt_bytes(todo)}" if v.get("unit") == "bytes" else f"of {todo:,}"
                cell = {"state": "run", "pct": v.get("pct"), "catch_up": v.get("catch_up"), "of": of}
            elif v.get("finding") and v.get("phase") == p:
                cell = {"state": "find"}
            elif p in took:
                cell = {"state": "done", "took": fmt_seconds(took[p])}
            elif p in empty or (grouping and not d.get("failed")):
                cell = {"state": "none"}
            else:
                cell = {"state": "wait"}
            cells.append(cell)
        rows.append({"disk": name, "size": d.get("walked_bytes", 0), "cells": cells})
    return {"stages": stages, "rows": rows}


def stage_summary(live: dict, views: dict) -> str:
    """One line over the table: who works on what, who waits for Group."""
    disks = live.get("disks_order") or list(live.get("disks") or {})
    working: dict[str, list[str]] = {}
    for name in disks:
        v = views.get(name) or {}
        if v.get("busy") or v.get("finding"):
            working.setdefault(stage_title(v.get("phase") or ""), []).append(name)
    ready = [n for n in disks if (live.get("disks") or {}).get(n, {}).get("state") == "finished"
             and not (views.get(n) or {}).get("busy")]
    parts = [f"{sum(len(v) for v in working.values())} of {len(disks)} disks working"]
    parts += [f"{_names(ns)} in {stage}" for stage, ns in working.items()]
    if ready:
        parts.append(f"{_names(ready)} {'is' if len(ready) == 1 else 'are'} ready for Group")
    return " · ".join(parts)


def _names(names: list[str]) -> str:
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def fmt_seconds(sec: float) -> str:
    """'45 s', '12 min', '2 h 05 min'."""
    s = int(round(max(0.0, sec)))
    if s < 60:
        return f"{s} s"
    h, m = divmod(s // 60, 60)
    return f"{h} h {m:02d} min" if h else f"{m} min"


def fmt_bytes(n: float | None) -> str:
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB", "TB", "PB"):
        if abs(n) < 1000 or unit == "PB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1000
    return f"{n:.1f} PB"


# -- what the status card shows ------------------------------------------------------

ETA_MIN_SECONDS = 15        # no ETA until a phase has run this long
ETA_FIRM_FRACTION = 0.01    # below 1% done the ETA is marked rough
ETA_MIN_FRACTION = 0.001    # ... and none at all below 0.1%


def _eta(done: float, todo: float, spent: float, paused: bool) -> tuple[str, bool]:
    """Time left in a phase from how long the done part took: X% done in Y
    seconds leaves Y * (100 - X) / X. Files take very different times to
    process, so the speed over the last few seconds made the ETA jump about;
    the average over the whole phase so far only drifts. Returns the text and
    whether it is still rough (under 1% done)."""
    if paused:
        return "paused", False
    if not todo or done <= 0 or spent < ETA_MIN_SECONDS:
        return "", False
    frac = done / todo
    if frac < ETA_MIN_FRACTION:
        return "", False
    left = spent * (1 - frac) / frac
    if left < 1:
        # Every byte or file is counted but the phase is still running (an
        # archive is saved to the index after its last byte is read): "about
        # 0 s left" for minutes would not be true.
        return "finishing", False
    return "about " + fmt_seconds(left) + " left", frac < ETA_FIRM_FRACTION


def running_pct(done: float, todo: float) -> float:
    """How far a running phase is, rounded down to 0.1%. It stays at 99.9 at
    most: the phase ends after its last byte is counted (an archive's contents
    still have to be saved), and 100% with work left looks stuck."""
    if todo <= 0:
        return 0.0
    return min(99.9, math.floor(1000 * max(0.0, done) / todo) / 10)


FILE_CLOCK_SECONDS = 10  # show how long the current file has taken from then on


def disk_view(d: dict, plan: list[str], active: float, paused: bool, last_walked: int = 0,
              last_took: float | None = None) -> dict:
    """One disk's own phase x of y, progress and ETA, in the scan's job queue."""
    phase = d.get("phase") or ""
    out: dict[str, Any] = {"phase": phase, "phase_name": phase_name(phase) if phase else "",
                           "phase_no": plan.index(phase) + 1 if phase in plan else 0, "busy": bool(d.get("busy")),
                           "catch_up": bool(d.get("catch_up")), "pct": None, "eta": "", "unit": "files",
                           "done": 0, "todo": 0, "rough": False,
                           "last_took": fmt_seconds(last_took) if last_took and last_took >= 1 else ""}
    if d.get("finding") and not out["busy"]:
        # Looking through the index for this phase's files: work too, with a clock.
        f = d["finding"]
        out.update(finding=True, phase=f, phase_name=phase_name(f), phase_no=d.get("finding_no") or 0,
                   finding_for=fmt_seconds(active - d.get("finding_since", active)))
        return out
    if not out["busy"]:
        return out
    # Time in this phase, and on the current file once it takes a while: a disk
    # that works on one big file (a 50 GB Takeout zip, a long video) still shows
    # a clock that moves.
    out["elapsed"] = fmt_seconds(active - d.get("phase_active", active))
    if d.get("current") and (on := active - d.get("current_since", active)) >= FILE_CLOCK_SECONDS:
        out["on_file"] = fmt_seconds(on)
    if phase == "walk":
        done, todo, out["rough"] = d.get("walked", 0), last_walked, True
        todo = todo if todo > done else 0
    elif d.get("todo_bytes"):
        done, todo, out["unit"] = d.get("done_bytes", 0), d["todo_bytes"], "bytes"
    else:
        done, todo = d.get("done_files", 0), d.get("todo_files", 0)
    out["done"], out["todo"] = done, todo
    if todo:
        out["pct"] = running_pct(done, todo)
        out["eta"], rough = _eta(done, todo, active - d.get("phase_active", 0.0), paused)
        out["rough"] = out["rough"] or rough
    return out


def queue_view(live: dict, now: float, last: dict | None = None) -> dict:
    """The scan's job queue: every disk moves through the phases on its own,
    so each has its own phase x of y and ETA (``disks``). The scan as a whole
    is shown as a range, from the earliest phase a disk still has to do to the
    furthest one a disk is working on, and each segment of the bar fills as disks get
    through it. When the busy disks are all in the same phase, the totals,
    speed and ETA are added up for that phase, as without the queue."""
    plan: list[str] = live.get("plan") or []
    disks: dict = live.get("disks") or {}
    last = last or {}
    last_disks, last_times = last.get("disks") or {}, last.get("disk_times") or {}
    paused, active = bool(live.get("paused_since")), live.get("active", 0.0)
    views = {}
    for name, d in disks.items():
        took = (last_times.get(name) or {}).get(d.get("phase") or "") or (last.get("phase_times") or {}).get(
            d.get("phase") or "")
        views[name] = disk_view(d, plan, active, paused, (last_disks.get(name) or {}).get("walked", 0), took)
    end = len(plan) - 1  # "group": every disk is through the queue
    pos = [min(int(d.get("pos", 0)), end) for d in disks.values()] or [0]
    busy = [v for v in views.values() if v["busy"]]
    # From the earliest phase a disk still has to do to the furthest one a disk is in now.
    lo = min([p for p in pos if p < end] or [end])
    working = [v for v in views.values() if v["busy"] or v.get("finding")]
    hi = max([lo, *(v["phase_no"] - 1 for v in working if v["phase_no"])])
    phases = {v["phase"] for v in busy}
    out: dict[str, Any] = {"plan": [{"key": p, "name": phase_name(p)} for p in plan], "per_disk": True,
                           "phase_no": lo + 1, "phase_hi": hi + 1, "phase_count": len(plan),
                           "phase_name": "", "pct": None, "eta": "", "rough": False, "unit": "files",
                           "done": 0, "todo": 0, "busy": len(working), "disks": views, "last_took": "",
                           "walk": phases == {"walk"},
                           "rate_files": live.get("rate_files", 0.0), "rate_bytes": live.get("rate_bytes", 0.0)}
    if len(phases) == 1:
        (phase,) = phases
        out["phase_name"] = phase_name(phase)
        if lo == hi:
            out["phase_no"] = out["phase_hi"] = plan.index(phase) + 1 if phase in plan else lo + 1
        out["unit"] = busy[0]["unit"]
        out["rough"] = busy[0]["rough"]
        done, todo = sum(v["done"] for v in busy), sum(v["todo"] for v in busy)
        out["done"], out["todo"] = done, todo
        if phase == "walk":
            ds = disks.values()
            out["walked_bytes"] = sum(d.get("walked_bytes", 0) for d in ds)
            out["walked_dirs"] = sum(d.get("walked_dirs", 0) for d in ds)
        if todo and all(v["todo"] for v in busy):
            out["pct"] = running_pct(done, todo)
            started = min(disks[n].get("phase_active", 0.0) for n, v in views.items() if v["busy"])
            out["eta"], rough = _eta(done, todo, active - started, paused)
            out["rough"] = out["rough"] or rough
        if len(busy) == 1:
            out["last_took"] = busy[0]["last_took"]
    elif lo == hi:
        out["phase_name"] = phase_name(plan[lo]) if plan else ""
    n = len(pos)
    segments = []
    for k, p in enumerate(plan):
        through = sum(1 for x in pos if x > k)
        here = any(v["busy"] and v["phase"] == p for v in views.values())
        state = "done" if through == n and k < end else "now" if (through or here) and k < end else "todo"
        segments.append({"name": phase_name(p), "state": state, "pct": round(100 * through / n, 1) if n else 0,
                         "title": f"{phase_name(p)}: {through} of {n} disks done" if k < end else phase_name(p)})
    out["segments"] = segments
    out["grid"] = stage_grid(live, plan, views)
    out["working_stages"] = list(dict.fromkeys(stage_title(v["phase"]) for v in working if v.get("phase")))
    out["summary"] = stage_summary(live, views)
    return out


def progress_view(live: dict, now: float, last_walked: int = 0, last_times: dict | None = None,
                  last: dict | None = None) -> dict:
    """Phase x of y, how far the current phase is, and a rough ETA for it.

    The ETA is the phase's working time so far (pauses left out) scaled by the
    work left (see ``_eta``): steady, and honest about being per phase. Later phases depend on
    what earlier ones find, so there is no ETA for the whole scan. While
    walking, the total is the number of files the last scan walked, if any.
    """
    if live.get("per_disk"):
        return queue_view(live, now, last or {"phase_times": last_times or {}})
    plan: list[str] = live.get("plan") or []
    phase = live.get("phase") or ""
    key = phase if phase in plan else ("group" if phase in ("similar", "media_pairs", "done") and "group" in plan else "")
    out: dict[str, Any] = {"plan": [{"key": p, "name": phase_name(p)} for p in plan],
                           "phase_no": plan.index(key) + 1 if key else 0, "phase_count": len(plan),
                           "phase_name": phase_name(phase) if phase else "", "pct": None, "eta": "",
                           "rough": False, "unit": "files", "done": 0, "todo": 0, "walk": phase == "walk",
                           "rate_files": live.get("rate_files", 0.0), "rate_bytes": live.get("rate_bytes", 0.0)}
    disks = (live.get("disks") or {}).values()
    if phase == "walk":
        done = sum(d.get("walked", 0) for d in disks)
        todo = last_walked if last_walked > done else 0
        out["rough"] = True
        out["walked_bytes"] = sum(d.get("walked_bytes", 0) for d in disks)
        out["walked_dirs"] = sum(d.get("walked_dirs", 0) for d in disks)
    elif any(d.get("todo_bytes") for d in disks):
        done, todo = sum(d.get("done_bytes", 0) for d in disks), sum(d.get("todo_bytes", 0) for d in disks)
        out["unit"] = "bytes"
    elif any(d.get("todo_files") for d in disks):
        done, todo = sum(d.get("done_files", 0) for d in disks), sum(d.get("todo_files", 0) for d in disks)
    else:
        done, todo = live.get("done") or 0, live.get("todo") or 0
        out["unit"] = live.get("unit") or "files"  # "steps": a share of the work, not files
    out["done"], out["todo"] = done, todo
    if phase and phase != "done":
        out["elapsed"] = fmt_seconds(live.get("active", 0.0) - live.get("phase_active", 0.0))
    if todo:
        out["pct"] = running_pct(done, todo)
        spent = live.get("active", 0.0) - live.get("phase_active", 0.0)
        out["eta"], rough = _eta(done, todo, spent, bool(live.get("paused_since")))
        out["rough"] = out["rough"] or rough
    # how long this phase took in the last scan: a rough guide while the ETA has nothing to go on
    took = (last_times or {}).get(phase)
    out["last_took"] = fmt_seconds(took) if took else ""
    # whole-plan bar: each phase one segment
    no = out["phase_no"]
    out["segments"] = [{"name": phase_name(p), "state": "done" if i + 1 < no else "now" if i + 1 == no else "todo",
                        "pct": out["pct"] if i + 1 == no else None} for i, p in enumerate(plan)]
    if plan and live.get("disks") and key == "group":
        out["grid"] = stage_grid({**live, "pct": out["pct"]}, plan)  # every disk through the queue: Group runs
    return out
