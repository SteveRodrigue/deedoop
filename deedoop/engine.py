"""The exact-duplicate scan: walk, partial hash, full hash, group.

Reads are organised per disk, as a queue of jobs: one job is one phase on one
disk. In ``single`` mode one job runs at a time, so only one array disk works
at a time; in ``parallel`` mode up to ``parallel_disks`` jobs run at once, never
two on the same disk. Whenever a slot frees up it takes the next job that is
ready: the earliest phase first, then the first disk. A disk that finished a
phase goes on to its next one while the other disks are still in theirs; no
slot waits for every disk to finish a phase (see :func:`run_queue`).

Most phases only look at the disk's own files. Three compare files across
disks (``CROSS_DISK``): the quick hash (same size as a file elsewhere), the
full hash (same quick hash) and the stream hash (same length and stream
layout). A disk runs them as soon as it gets to them, with what the index
knows then; when another disk later adds files or hashes they could match, the
disk gets a catch-up job for the files that match now. Building the groups is
the one step that waits for every disk.

Hashes are computed lazily: only files that share a size with another
physical file get a partial hash, and only files that also share a partial
hash get a full BLAKE3 hash.

The scan is resumable: hashes are committed as they are made, and roots
already walked by an interrupted job are not walked again when it resumes.
"""

from __future__ import annotations

import bisect
import hashlib
import itertools
import json
import logging
import os
import re
import sqlite3
import threading
import time
import warnings
import zipfile
from collections.abc import Callable
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from pathlib import Path

from . import backups, db, dirty, pace, prune, scanners
from .archive_index import (
    archive_candidates,
    archive_disk,
    archives_with_keys,
    json_disk,
    loose_json_candidates,
    needed_version,
    pair_sidecars,
    refresh_coverage,
)
from .archives import hash_members
from .categories import group_category
from .control import Control, JobProblem, Status, Stopped, fmt_bytes, fmt_seconds, phase_name
from .discovery import natural_key, sync_share_roots
from .hashing import SMALL, Expected, FileChanged, full_hash, partial_hash
from .imaging import IMAGE_HASH_EXTS, MAX_IMAGE_BYTES, NotAnImage, read_and_hash_image, read_image_bytes
from .limits import ArchiveTooLarge
from .metadata import METADATA_EXTS, Reader, exiftool_available
from .scanner import BATCH_ROWS, Excluder, walk_root
from .similar import DEFAULT_THRESHOLD, MAX_DISTANCE, rebuild_pairs, rebuild_similar_groups, similar_hashes

log = logging.getLogger("deedoop.engine")

META_BATCH = 100
# Phases whose progress is shown in bytes rather than files.
BYTE_PHASES = {"hash_full", "hash_image", "hash_similar", "archives", "hash_stream"}


@dataclass
class ScanContext:
    db_path: Path
    mnt: Path
    job_id: int
    control: Control
    status: Status
    index_on_array: bool = False  # set by run_scan: scan results wait in memory longer (see pace.py)
    # The last scan that finished with the same settings: phases look only at
    # files added or changed since, and at files whose read failed (dirty.py).
    since: int | None = None
    # Archives being read now, by (size, quick hash): another disk with a copy waits
    # for it instead of reading it too (archive_index._Claim).
    archive_claims: threading.Condition = field(default_factory=threading.Condition)
    archive_claimed: dict = field(default_factory=dict)


def _disks_in_order(rows: list[sqlite3.Row]) -> list[str]:
    """Array disks first (disk1, disk2, ... disk10), then pools and other devices."""
    return sorted({r["disk"] for r in rows},
                  key=lambda d: (0 if re.fullmatch(r"disk\d+", d) else 1, natural_key(d)))


@dataclass
class Scan:
    """One scan as the scanner plugins see it (see ``scanners.py``)."""

    ctx: ScanContext
    conn: sqlite3.Connection
    settings: dict
    disks: list[str]
    min_size: int = 1
    pairs: bool = True  # rebuild similar pairs and archive coverage too (False after a change: groups only)
    # What the scan changed (dirty.py): None rebuilds every group, else only what it names.
    changed: dirty.Dirty | None = None
    steps: list = field(default_factory=list)
    _once: set = field(default_factory=set)

    def once(self, name: str) -> bool:
        """True when a hook shared by two scanners already ran in this scan."""
        if name in self._once:
            return True
        self._once.add(name)
        return False

    def run_phase(self, phase: str, candidates: Candidates, worker: Worker) -> None:
        """Add a phase to the scan: ``candidates(conn, disk)`` lists what the
        phase reads on one disk, ``worker(ctx, disk, phase, rows, settings)``
        reads it. The phases run later, disk by disk, through the job queue."""
        if all(st.phase != phase for st in self.steps):
            self.steps.append(Step(phase, candidates, worker))


# Phases whose files on one disk depend on the files of the other disks.
CROSS_DISK = frozenset({"hash_partial", "hash_full", "hash_stream"})
# Phases that add what a cross-disk phase compares: files (walk, archive
# members), quick and full hashes (photos give both), and stream layouts.
FEEDS = frozenset({"walk", "archives", "hash_image", "probe", "hash_partial", "hash_full"})

Candidates = Callable[[sqlite3.Connection, str], list]
Worker = Callable[..., "int | None"]


@dataclass(frozen=True)
class Step:
    phase: str
    candidates: Candidates
    worker: Worker


def slots(settings: dict, disks: int) -> int:
    """How many jobs run at once: the parallel-disk limit, one in single mode."""
    if settings["disk_mode"] != "parallel" or disks < 2:
        return 1
    return max(1, min(int(settings["parallel_disks"]), disks))


def run_queue(scan: Scan, steps: list[Step]) -> list[BaseException]:
    """Run every step on every disk as a queue of (disk, phase) jobs.

    Each disk goes through ``steps`` in order. ``slots`` jobs run at once and
    never two on one disk; a free slot takes the ready job with the earliest
    phase (then the first disk), so with 2 slots and 4 disks, disk 1 starts
    its second phase as soon as disks 3 and 4 have both started walking, and
    no slot waits for the other disks to finish a phase.

    A disk runs a cross-disk phase with what the index knows when it starts.
    When a phase that feeds it then finds new work on any disk, every disk
    that already started that cross-disk phase gets it again (a catch-up job:
    the files are skipped once hashed, so it reads only the new matches). A
    catch-up only follows a phase that found work and only goes to later
    phases, so the queue always ends.

    A job that fails (a bug, a damaged file the reader did not expect) stops
    only its own disk: the error is logged at once, the disk shows it, and the
    other disks carry on (v0.17.1: the whole queue used to stop taking jobs
    while one disk kept walking, and the idle disks showed "waiting for a free
    slot"). The errors are returned, for the scan to report once the groups
    are built. Stop, and errors that are not the job's own (out of memory),
    still end the whole queue.
    """
    ctx, st, settings, disks = scan.ctx, scan.ctx.status, scan.settings, scan.disks
    # One folder per disk tells pace which drive to watch for the busy target.
    folders = {r["disk"]: r["path"] for r in scan.conn.execute(
        "SELECT disk, path FROM roots WHERE enabled = 1 ORDER BY path DESC")}
    told: set[str] = set()
    aside_log: dict[str, Callable[[float], None]] = {}  # one "stepping aside" logger per disk, quiet for 10 minutes
    order = {d: i for i, d in enumerate(disks)}
    plan = [s.phase for s in steps]
    pending: dict[str, list[int]] = {d: list(range(len(steps))) for d in disks}
    started: dict[str, set[int]] = {d: set() for d in disks}
    finished: dict[str, set[int]] = {d: set() for d in disks}
    running: dict[Future, tuple[str, int]] = {}
    n_slots = slots(settings, len(disks))
    failed: dict[str, BaseException] = {}
    failed_at: dict[str, int] = {}

    def show() -> None:
        busy = {d: i for d, i in running.values()}
        for d in disks:
            pos = min([*pending[d], *([busy[d]] if d in busy else [])], default=len(steps))
            if d in busy:
                st.disk(d, pos=pos)
            elif d in failed:
                e = failed[d]
                st.disk(d, pos=failed_at[d], busy=False, current="", finding="", state="stopped by an error",
                        failed=f"{phase_name(steps[failed_at[d]].phase)}: {type(e).__name__}: {e}"[:300])
            else:
                # Only says "free slot" when every slot is in use: anything else would not be true.
                wait_for = ("waiting for a free slot" if n_slots > 1 else "waiting") if len(running) >= n_slots \
                    else "waiting for the scan to stop" if error is not None else "ready"
                st.disk(d, pos=pos, busy=False, current="", finding="",
                        state=wait_for if pending[d] else "finished")
        lowest = min(min([*pending[d], *([busy[d]] if d in busy else [])], default=len(steps)) for d in disks)
        st.set(phase=plan[min(lowest, len(plan) - 1)])  # "group" follows once the queue is empty

    # What each phase reads. Most phases only look at the disk's own files, so
    # each disk finds its own list, on its own, and never waits for another
    # disk (v0.14.4: a shared list made disks queue behind each other's search).
    # The cross-disk phases compare every disk's files, so one list is found
    # for every disk and shared out. ``fed`` counts, per disk and phase, the
    # runs of a phase that feeds others and found work: a disk takes its share
    # of a cross-disk list only if no disk fed new files in an earlier phase
    # since the list was found.
    fed = {d: [0] * len(steps) for d in disks}
    found: dict[str, tuple[tuple, dict[str, list]]] = {}

    def inputs(k: int) -> tuple:
        return tuple(n for d in disks for n in fed[d][:k])
    locks = {s.phase: threading.Lock() for s in steps if s.phase in CROSS_DISK}

    def search(disk: str | None, step: Step) -> list:
        t0 = time.monotonic()
        rows = _query(ctx, step, disk)
        if (took := time.monotonic() - t0) >= 10:
            st.log("info", f"{disk + ': ' if disk else ''}finding files for {phase_name(step.phase).lower()}"
                           f"{'' if disk else ' on every disk'} took {fmt_seconds(took)}")
        return rows

    def candidates(disk: str, step: Step) -> list:
        st.disk_finding(disk, step.phase, plan.index(step.phase) + 1)
        st.disk(disk, thread=str(threading.get_ident()))  # the heartbeat matches its database waits to the disk
        if step.phase not in CROSS_DISK:
            return search(disk, step)
        k = plan.index(step.phase)
        with locks[step.phase]:  # a second disk waits here for the list the first one is finding
            seen, by_disk = found.get(step.phase, ((), {}))
            if disk not in by_disk or seen != inputs(k):
                seen = inputs(k)
                by_disk = {d: [] for d in disks}
                for r in search(None, step):
                    by_disk.setdefault(r["disk"], []).append(r)
                found[step.phase] = (seen, by_disk)
            return by_disk.pop(disk, [])

    def job(disk: str, i: int, catch_up: bool) -> tuple[int, bool]:
        step = steps[i]
        rows = candidates(disk, step)
        if not rows:
            st.disk_empty(disk, step.phase)
            return 0, False
        byte_phase = step.phase in BYTE_PHASES
        todo_bytes = sum(r["size"] for r in rows) if byte_phase else 0
        st.disk_phase(disk, step.phase, todo_files=0 if step.phase == "walk" else len(rows), todo_bytes=todo_bytes,
                      done_files=0, done_bytes=0, catch_up=catch_up)
        what = "folders" if step.phase == "walk" else "files"
        size = f", {fmt_bytes(todo_bytes)}" if byte_phase else ""
        extra = "; catch-up for files that match files found on other disks since" if catch_up else ""
        st.log("info", f"{disk}: {phase_name(step.phase)} ({len(rows):,} {what}{size}{extra})")
        if disk not in aside_log:
            aside_log[disk] = pace.seldom(lambda bps, disk=disk: st.log(
                "info", f"{disk}: another program is reading this disk ({fmt_bytes(int(bps))}/s), so deedoop waits "
                        f"until it has been free for {pace.ASIDE_SECONDS:.0f} s"))
        def waiting_aside(disk: str = disk) -> None:  # called about once a second while the disk steps aside
            st.aside(disk)
            ctx.control.checkpoint()

        def report(window: dict, disk: str = disk) -> None:  # every 10 min: where this disk's time went
            st.log("info", f"{disk}: {pace.describe_window(window)}")

        with pace.for_disk(settings, folders.get(disk), on_aside=aside_log[disk],
                           checkpoint=waiting_aside, on_report=report) as limit:  # gentle: see pace.py
            if disk not in told and pace.busy_target(settings):
                told.add(disk)
                st.log("info", f"{disk}: kept about {pace.busy_target(settings)}% busy" if isinstance(limit, pace.Governor)
                       else f"{disk}: its drive's busy time cannot be read here, so it is read at most "
                            f"{pace.limit_bytes(settings) // 1_000_000} MB/s")
                if isinstance(limit, pace.Governor) and limit.others and limit.seen is None:
                    st.log("info", f"{disk}: this kernel does not say which program read what, so deedoop cannot "
                                   "step aside when another program reads this disk")
            got = step.worker(ctx, disk, step.phase, rows, settings)
        if step.phase in dirty.PHASE_FLAGS:
            _note_phase(ctx, step.phase)
        st.disk_phase_done(disk)
        return (got if isinstance(got, int) else len(rows)), True

    error: BaseException | None = None
    with ThreadPoolExecutor(max_workers=n_slots, thread_name_prefix="disk") as pool:
        show()
        while True:
            busy = {d for d, _ in running.values()}
            while error is None and len(running) < n_slots:
                ready = [d for d in disks if pending[d] and d not in busy]
                if not ready:
                    break
                d = min(ready, key=lambda x: (pending[x][0], order[x]))
                i = pending[d].pop(0)
                catch_up = i in finished[d]
                started[d].add(i)
                running[pool.submit(job, d, i, catch_up)] = (d, i)
                busy.add(d)
            show()
            if not running:
                break
            done, _ = wait(list(running), return_when=FIRST_COMPLETED)
            for fut in done:
                d, i = running.pop(fut)
                try:
                    work, ran = fut.result()
                except Exception as e:  # noqa: BLE001 - one disk's failure must not stall the others
                    if isinstance(e, Stopped):
                        error = error or e
                        continue
                    failed[d], failed_at[d] = e, i
                    pending[d].clear()  # its later phases would read what this one did not write
                    # the traceback to the container log only (the scan log gets the line below)
                    logging.getLogger("deedoop.queue").error("%s failed on %s", steps[i].phase, d, exc_info=e)
                    st.log("error", f"{d}: {phase_name(steps[i].phase)} failed ({type(e).__name__}: {e})"[:400]
                           + ". This disk stops here; the other disks carry on, and the next scan tries it again.")
                    continue
                except BaseException as e:  # noqa: BLE001 - re-raised once the running jobs are back
                    error = error or e
                    continue
                finished[d].add(i)
                if steps[i].phase in FEEDS and (work or (ran and steps[i].phase == "walk")):
                    fed[d][i] += 1  # (a walk may also have found files gone)
                if work and steps[i].phase in FEEDS:
                    for other in disks:
                        for j in range(i + 1, len(steps)):
                            if steps[j].phase in CROSS_DISK and j in started[other] and j not in pending[other]:
                                bisect.insort(pending[other], j)
    if error is not None:
        raise error
    if not failed:
        _save_cursor(scan.conn, ctx.job_id, {"phase": "queue_done"})
    return list(failed.values())


def _note_phase(ctx: ScanContext, phase: str) -> None:
    """A phase read something: note what it feeds, for the scan's end (dirty.py)."""
    c = db.connect(ctx.db_path)
    try:
        with db.Tx(c):
            dirty.flag(c, *dirty.PHASE_FLAGS[phase])
    finally:
        c.close()


def _query(ctx: ScanContext, step: Step, disk: str | None) -> list:
    """Run a phase's candidate query on its own connection. Stop interrupts it:
    on a large index it can run for minutes."""
    c = db.connect(ctx.db_path)
    db.watch(c, stop=lambda: ctx.control.stopping)  # also tells the heartbeat a query is running
    try:
        dirty.set_since(c, ctx.since)
        return step.candidates(c, disk)
    except sqlite3.OperationalError:
        ctx.control.checkpoint()  # raises Stopped when that is why the query ended
        raise
    finally:
        c.close()


# -- Pillow's warnings about damaged metadata ------------------------------------------
# Pillow warns (to stderr, once per message, with no file name) when a photo's EXIF
# block is truncated or malformed. The picture itself is usually fine. A scan sends
# them to the scan log instead, once per file and with its path, so they can be
# found; the container log stays readable.

_reading = threading.local()
_show_warning = warnings.showwarning


def _route_warning(message, category, filename, lineno, file=None, line=None):  # noqa: ANN001 - warnings API
    path, status = getattr(_reading, "path", None), getattr(_reading, "status", None)
    if path and status is not None and issubclass(category, UserWarning) and f"{os.sep}PIL{os.sep}" in filename:
        if getattr(_reading, "warned", None) != path:
            _reading.warned = path
            status.log("warn", f"{path}: damaged metadata ({str(message).strip()}); the picture itself was read")
        return
    _show_warning(message, category, filename, lineno, file, line)


def _route_pillow_warnings() -> None:
    warnings.filterwarnings("always", category=UserWarning, module=r"PIL\.")
    warnings.showwarning = _route_warning


def run_scan(ctx: ScanContext) -> dict:
    _route_pillow_warnings()
    ctx.index_on_array = pace.index_on_array(ctx.db_path.parent, ctx.mnt)
    if ctx.index_on_array:
        # every connection this scan opens checkpoints rarely; the worker's
        # regular WAL shrink still copies the log in about once a minute
        db.AUTOCHECKPOINT_PAGES = pace.ARRAY_AUTOCHECKPOINT_PAGES
    try:
        return _run_scan(ctx)
    finally:
        db.AUTOCHECKPOINT_PAGES = db.DEFAULT_AUTOCHECKPOINT_PAGES


def _run_scan(ctx: ScanContext) -> dict:
    conn = db.connect(ctx.db_path)
    try:
        sync_share_roots(conn, ctx.mnt)
        _drop_vanished(conn, ctx)
        settings = db.get_settings(conn)
        roots = conn.execute("SELECT * FROM roots WHERE enabled = 1 ORDER BY path").fetchall()
        if not roots:
            raise JobProblem("Nothing to scan: no share or folder is selected. Tick the shares to scan "
                             "on the Setup screen, save, then start the scan again.")
        disks = _disks_in_order(roots)
        st = ctx.status
        sig = scan_signature(conn, settings)
        ctx.since = last_scan_like(conn, sig)  # phases then look at what changed since (dirty.py)
        on = scanners.active_keys(settings)
        st.set(phase="walk", disks_order=disks, mode=settings["disk_mode"], scanners=on,
               plan=scanners.plan(settings), slots=slots(settings, len(disks)))
        st.log("info", f"{len(roots)} folders on {len(disks)} disks, "
                       f"{'one disk at a time' if slots(settings, len(disks)) == 1 else str(slots(settings, len(disks))) + ' disks at once, each on to its next phase as soon as it is done'}, "
                       f"{pace.describe(settings)}; "
                       f"{'index on the array, so results are written about once a minute; ' if ctx.index_on_array else ''}"
                       f"scanners: {', '.join(scanners.REGISTRY[k].label for k in on) or 'none (raw content only)'}")
        for d in disks:
            st.disk(d, state="waiting", pos=0)

        # 1. walk
        excluder = Excluder(settings["exclusions"])

        def walk_candidates(_c: sqlite3.Connection, disk: str) -> list[sqlite3.Row]:
            # roots already walked before a restart are not walked again
            return [r for r in roots if (disk is None or r["disk"] == disk) and r["last_scan_job"] != ctx.job_id]

        def walk_disk(ctx: ScanContext, disk: str, phase: str, rows: list[sqlite3.Row], settings: dict) -> int:
            c = db.connect(ctx.db_path)
            try:
                st.disk(disk, state="walking")
                files = new = changed = dropped = 0
                for r in rows:
                    res = walk_root(c, r, ctx.job_id, excluder, ctx.control, st,
                                    batch_seconds=pace.flush_seconds(settings, ctx.index_on_array),
                                    batch_rows=pace.ARRAY_BATCH_ROWS if ctx.index_on_array else BATCH_ROWS)
                    files, new, changed = files + res.files, new + res.new, changed + res.changed
                    dropped += res.dropped
                st.disk(disk, state="walked", current="")
                st.log("info", f"{disk}: {files:,} files, {new:,} new, {changed:,} changed, "
                               f"{dropped:,} no longer on disk (dropped from the index)")
                return new + changed + dropped
            finally:
                c.close()

        scan = Scan(ctx, conn, settings, disks, max(1, int(settings["min_size"])))
        scan.run_phase("walk", walk_candidates, walk_disk)
        # 2. scanners that read before the exact hashes: archives, photos, media headers
        for key in scanners.active_keys(settings):
            if scanners.REGISTRY[key].index:
                scanners.hook(scanners.REGISTRY[key].index)(scan)
        # 3. metadata: headers only, through ExifTool, for the photo and video scanners
        if settings["metadata"] and (exts := scanners.exiftool_exts(settings)):
            if exiftool_available():
                scan.run_phase("metadata", lambda c, d: _metadata_candidates(c, exts, disk=d), _metadata_disk)
            else:
                log.warning("exiftool not found; skipping metadata")
        # 4. partial hashes, 5. full hashes: every file type, always
        for phase in ("hash_partial", "hash_full"):
            scan.run_phase(phase, lambda c, d, phase=phase: _candidates(c, phase, scan.min_size, disk=d), _hash_disk)
        # 6. scanners that need the exact hashes: media stream hashes
        for key in scanners.active_keys(settings):
            if scanners.REGISTRY[key].after_hashes:
                scanners.hook(scanners.REGISTRY[key].after_hashes)(scan)

        # every phase above, disk by disk, as one queue of jobs
        st.set(per_disk=True, plan=[s.phase for s in scan.steps] + ["group"])
        st.set(phase="walk")
        failures = run_queue(scan, scan.steps)
        # Archives a walk found gone that did not turn up elsewhere (moved) go now,
        # before the groups are built. A stopped scan keeps them for the next one.
        if n := prune.drop_parked(conn):
            st.log("info", f"{n:,} archive{'s' if n > 1 else ''} no longer on disk dropped from the index")

        # 7. groups: the one step that needs every disk (with what the disks
        # that did not fail found, so the pages are as current as they can be).
        # Only what the scan changed is rebuilt, and nothing when it changed
        # nothing (frugal rule, 2026-12-08; dirty.py).
        st.set(phase="group", per_disk=False)
        changed = dirty.read(conn)
        if ctx.since is not None and changed.empty and not failures:
            st.log("info", "Nothing changed since the last scan: the duplicate groups and page totals stay as they are")
            st.set(phase="done")
            return {**last_scan_result(conn), "sig": sig, "unchanged": True}
        scan.changed = changed if ctx.since is not None and not changed.full else None
        summary = regroup(conn, settings, scan=scan)
        summary["sig"] = sig
        if not failures:
            # what no file needs any more: members of nested archives that are gone,
            # review decisions about photos and recordings no file has (prune.py)
            orphans = prune.drop_orphans(conn)
            if any(orphans.values()):
                st.log("info", f"Dropped {orphans['members']:,} archive members of archives that are gone, "
                               f"{orphans['reviews'] + orphans['media_reviews']:,} review decisions about files "
                               "that are gone")
        st.set(phase="done")
        if failures:
            raise failures[0]  # the job ends as failed, with the first error and its traceback
        return summary
    finally:
        conn.close()


def _drop_vanished(conn: sqlite3.Connection, ctx: ScanContext) -> None:
    """Forget the files of scan folders deleted from a disk that is still there (prune.py)."""
    for r in prune.vanished_roots(conn, ctx.mnt):
        n = prune.drop_root(conn, r)
        ctx.status.log("info", f"{r['path']} is no longer on {r['disk']}: {n:,} files dropped from the index")


def regroup(conn: sqlite3.Connection, settings: dict, scan: Scan | None = None, pairs: bool = True,
            status: Status | None = None) -> dict:
    """Rebuild every duplicate group from the stored hashes, for the scanners
    that are on, and drop the groups and marks of those that are off. Runs at
    the end of a scan, after changes, and when Setup turns a scanner off."""
    scan = scan or Scan(ScanContext(Path(), Path(), 0, Control(), status or Status()), conn, settings, [],
                        max(1, int(settings["min_size"])))
    scan.pairs = pairs
    st = scan.ctx.status
    ch = scan.changed
    st.set(step="exact copies")
    members = scanners.active(settings, "archive")
    if ch is None:
        summary = rebuild_exact_groups(conn, scan.min_size, members=members)
    else:  # only the groups of the hashes the scan touched (dirty.py)
        if keys := ch.keys["blake3"]:
            rebuild_exact_groups(conn, scan.min_size, members=members, only=keys)
        summary = {**method_totals(conn, "exact"), "partial": True}
    # The pages count the groups again now, not when the whole scan ends: the
    # later steps (similar photos, re-encoded songs) can take a while (summaries.py).
    st.set(groups_built=time.time())
    on = scanners.active_keys(settings)
    for key, s in scanners.REGISTRY.items():
        if key not in on and s.drop and ch is None:  # same settings as the last scan: nothing to drop
            scanners.hook(s.drop)(scan)
    for key in on:
        if scanners.REGISTRY[key].group:
            st.set(step=scanners.REGISTRY[key].label.lower())
            summary.update(scanners.hook(scanners.REGISTRY[key].group)(scan) or {})
            st.set(groups_built=time.time())
    methods = scanners.methods(settings)
    with db.Tx(conn):
        conn.execute(f"DELETE FROM marks WHERE method NOT IN ({','.join('?' * len(methods))})", methods)
        if scan.ctx.job_id:  # a scan: what it noted is rebuilt now (a stopped one keeps its notes)
            dirty.clear(conn)
    return summary


PAIR_CLEAR_BATCH = 50_000
HASH_FLUSH_ROWS = 1000


def _clear_pairs(conn: sqlite3.Connection, table: str = "similar_pairs",
                 checkpoint: Callable[[], None] | None = None, batch: int = PAIR_CLEAR_BATCH) -> None:
    """Delete a pair table in small transactions (WITHOUT ROWID, keyed by (a, b))."""
    while True:
        if checkpoint is not None:
            checkpoint()
        edge = conn.execute(
            f"SELECT a, b FROM {table} ORDER BY a, b LIMIT 1 OFFSET ?",  # noqa: S608 - SC5: internal table name
            (batch - 1,),
        ).fetchone()
        if edge is None:
            if conn.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone() is None:  # noqa: S608 - SC5
                break
            with db.Tx(conn):
                conn.execute(f"DELETE FROM {table}")  # noqa: S608 - SC5: internal table name
            break
        with db.Tx(conn):
            conn.execute(
                f"DELETE FROM {table} WHERE (a, b) <= (?, ?)",  # noqa: S608 - SC5: internal table name
                (edge[0], edge[1]),
            )


def drop_methods(conn: sqlite3.Connection, settings: dict, off: set[str],
                 checkpoint: Callable[[], None] | None = None) -> dict:
    """Setup turned these methods off: drop their groups, pairs and marks and
    nothing else. The groups that stay are already right (the frugal rule in
    CLAUDE.md); a full :func:`regroup` used to rebuild every group from 2M
    hashes. Turning a method on rebuilds nothing here: the next scan's settings
    differ from the last one, so it looks at every file."""
    with db.Tx(conn):
        for m in sorted(off):
            conn.execute("DELETE FROM groups WHERE method = ?", (m,))
            conn.execute("DELETE FROM marks WHERE method = ?", (m,))
    if "similar" in off and not scanners.active(settings, "photo"):
        _clear_pairs(conn, "similar_pairs", checkpoint=checkpoint)  # the photo scanner is off: its pairs go too
    if "media_similar" in off:
        _clear_pairs(conn, "media_pairs", checkpoint=checkpoint)
    return {"dropped": sorted(off)}


def method_totals(conn: sqlite3.Connection, method: str) -> dict:
    """Groups and wasted space of a method after a partial rebuild, for the
    scan's summary: one pass over the groups_wasted index, never the files."""
    n, w = conn.execute("SELECT COUNT(*), COALESCE(SUM(wasted), 0) FROM groups WHERE method = ? AND wasted > 0",
                        (method,)).fetchone()
    return {"groups": n, "wasted": w}


# Settings that change how a scan reads or shows things, not what it finds:
# changing them keeps the next scan narrowed (scan_signature). Any other key,
# including one added later, counts.
NOT_FOR_RESULTS = frozenset({
    "review_sort", "review_media_sort", "disk_mode", "parallel_disks", "scan_pace", "gentle_limit",
    "busy_target_pct", "step_aside", "read_limit_mbps", "hash_threads", "bench_applied", "bench_hint_dismissed",
    "allow_changes", "allow_direct_delete", "quarantine_days", "paranoid_checks", "public_view", "allowed_hosts",
    "resume_after_restart", "log_detail", "pause_for_parity", "schedule_enabled", "schedule_start", "schedule_end",
    "member_twins_checked",
})
SCAN_LOGIC = 1  # raise when what a phase looks for changes: the next scan then looks at every file


def scan_signature(conn: sqlite3.Connection, settings: dict) -> str:
    """What a scan's results depend on besides the files: the settings that
    matter, the folders, the scanners' plan and the archive reader's version.
    A scan with the same signature as the last finished one only looks at
    what changed since (dirty.py)."""
    data = {"settings": {k: v for k, v in settings.items() if k not in NOT_FOR_RESULTS},
            "roots": [tuple(r) for r in conn.execute("SELECT id, path, enabled FROM roots ORDER BY id")],
            "plan": sorted(scanners.plan(settings)), "methods": sorted(scanners.methods(settings)),
            "archive": needed_version(settings), "logic": SCAN_LOGIC}
    return hashlib.blake2b(json.dumps(data, sort_keys=True, default=str).encode(), digest_size=12).hexdigest()


def last_scan_result(conn: sqlite3.Connection) -> dict:
    """The summary the last finished scan returned ({} if none)."""
    row = conn.execute("SELECT progress FROM jobs WHERE type = 'scan' AND state = 'done' "
                       "ORDER BY id DESC LIMIT 1").fetchone()
    try:
        return ((json.loads(row["progress"]) or {}).get("result") or {}) if row and row["progress"] else {}
    except ValueError:
        return {}


def last_scan_like(conn: sqlite3.Connection, sig: str) -> int | None:
    """The id of the last scan, if it finished (no error, not stopped) with
    this signature; None otherwise (the scan then looks at every file)."""
    row = conn.execute("SELECT id, state, progress FROM jobs WHERE type = 'scan' AND state NOT IN ('queued', 'running') "
                       "ORDER BY id DESC LIMIT 1").fetchone()
    if row is None or row["state"] != "done" or not row["progress"]:
        return None
    try:
        result = (json.loads(row["progress"]) or {}).get("result") or {}
    except ValueError:
        return None
    return row["id"] if result.get("sig") == sig else None


# -- the photo scanner (milestones 2 and 4) --------------------------------------------


def photo_index(scan: Scan) -> None:
    settings, min_size = scan.settings, scan.min_size
    # one full read gives the image-data hash and the exact hashes
    similar = bool(settings["similar_matching"])
    if settings["image_matching"] or similar:
        scan.run_phase("hash_image", lambda c, d: _image_candidates(c, min_size, disk=d), _hash_disk)
    # perceptual hashes for photos indexed before similar matching was on
    if similar:
        scan.run_phase("hash_similar", lambda c, d: _similar_candidates(c, min_size, disk=d), _hash_disk)


def photo_plan(settings: dict) -> set[str]:
    out = set()
    if settings["image_matching"] or settings["similar_matching"]:
        out.add("hash_image")
    if settings["similar_matching"]:
        out.add("hash_similar")
    return out


def photo_group(scan: Scan) -> dict:
    conn, settings, min_size = scan.conn, scan.settings, scan.min_size
    members = scanners.active(settings, "archive")
    summary: dict = {}
    ch = scan.changed
    if not settings["image_matching"]:
        img = _drop_groups(conn, "image")
    elif ch is None:
        img = rebuild_image_groups(conn, min_size, members=members)
    else:
        if ch.keys["img_exact"]:
            rebuild_image_groups(conn, min_size, members=members, only=ch.keys["img_exact"])
        img = method_totals(conn, "image")
    summary.update({"image_groups": img["groups"], "image_wasted": img["wasted"]})
    if settings["similar_matching"] and ch is not None and dirty.PHOTO_PAIRS not in ch.flags:
        pass  # no photo fingerprint came or went: the pairs and their groups stay
    elif settings["similar_matching"]:
        if scan.pairs:
            st = scan.ctx.status
            st.set(phase="similar")
            summary["similar_pairs"] = rebuild_pairs(conn, progress=lambda **kw: st.set(**kw), log=st.log)
        sim = rebuild_similar_groups(conn, similar_threshold(settings))
        summary.update({"similar_groups": sim["groups"], "similar_wasted": sim["wasted"]})
    else:
        _drop_groups(conn, "similar")
        _clear_pairs(conn, "similar_pairs", checkpoint=scan.ctx.control.checkpoint)
    return summary


def photo_drop(scan: Scan) -> None:
    for m in ("image", "similar"):
        _drop_groups(scan.conn, m)
    _clear_pairs(scan.conn, "similar_pairs", checkpoint=scan.ctx.control.checkpoint)


# -- the archive scanner (milestone 3) ---------------------------------------------------


def archive_index(scan: Scan) -> None:
    # members are streamed through the same hashes, nothing is extracted
    settings = scan.settings
    scan.run_phase("archives", lambda c, d: archive_candidates(c, settings, disk=d), archive_disk)
    scan.run_phase("sidecars", lambda c, d: loose_json_candidates(c, settings, disk=d), json_disk)


def archive_group(scan: Scan) -> dict:
    conn, settings = scan.conn, scan.settings
    similar = scanners.active(settings, "photo") and settings["similar_matching"]
    ch = scan.changed
    if ch is None or ch.flags & {dirty.FILES, dirty.COVERAGE}:
        out = {"sidecars": pair_sidecars(conn)}
    else:
        out = {}
    t = similar_threshold(settings) if similar else None
    if not scan.pairs:
        pass
    elif ch is None or dirty.COVERAGE in ch.flags or (similar and dirty.PHOTO_PAIRS in ch.flags):
        refresh_coverage(conn, t)
    elif any(ch.keys.values()):
        # only the archives with a member that shares a touched file's content
        if only := archives_with_keys(conn, ch.keys):
            refresh_coverage(conn, t, only=only)
    if backups.hints_due(conn):
        # only after a backup set's volume or catalog was read, or a disk file was
        # proved to be in one (backups.py): the small backup tables, read once
        backups.refresh_hints(conn, scan.ctx.control.checkpoint)
    out["archives"] = conn.execute("SELECT COUNT(*) FROM archives").fetchone()[0]
    return out


def _save_cursor(conn: sqlite3.Connection, job_id: int, cursor: dict) -> None:
    conn.execute("UPDATE jobs SET cursor = ? WHERE id = ?", (json.dumps(cursor), job_id))


# One physical copy: a loose file is its device and inode (hardlinks are one
# copy); an archive member is a copy of its own.
PHYS = "CASE WHEN f.container_id = 0 THEN f.dev || ':' || f.inode ELSE 'm' || f.id END"

_LIVE = f"""
    SELECT f.id, f.size, f.dev, f.inode, f.mtime_ns, f.dir, f.name, f.container_id, {PHYS} AS phys,
           r.disk, r.path AS root_path {{extra}}
    FROM files f NOT INDEXED JOIN roots r ON r.id = f.root_id {{join}}
    WHERE f.state = 'present' AND r.enabled = 1 AND f.size >= :min
"""


def _candidates(conn: sqlite3.Connection, phase: str, min_size: int, disk: str | None = None) -> list[sqlite3.Row]:
    """Files to quick-hash (they share a size with another physical copy) or
    to hash in full (they also share a quick hash), on ``disk`` or on every
    disk. The copies they share it with may be on any disk. Nothing to look
    for when no file was added, changed or failed since the last scan (dirty.py)."""
    if not dirty.anything_touched(conn):
        if phase == "hash_full" and not _twins_done(conn, disk):
            return _with_member_twins(conn, [], min_size, disk)  # its once-only check (0.50)
        return []
    on_disk = "AND live.disk = :disk" if disk is not None else ""
    if phase == "hash_partial":
        live = _LIVE.format(extra="", join="")
        sql = f"""
            WITH live AS ({live}),
            keys AS (SELECT size FROM live GROUP BY size HAVING COUNT(DISTINCT phys) > 1)
            SELECT live.* FROM live JOIN keys USING (size)
            WHERE live.container_id = 0 {on_disk}
              AND NOT EXISTS (SELECT 1 FROM hashes h WHERE h.file_id = live.id AND h.kind = 'partial')
            ORDER BY live.disk, live.dev, live.inode
        """
    else:
        # Read only what can need a full hash, smallest set first, each list in
        # file id order so the index and the files table are read front to back.
        # 2026-12-13: the old search sat 20+ minutes in "finding files to
        # read" on a 2M-file index on an array disk. Despite NOT INDEXED, it
        # walked every quick hash in hash order and fetched each file by id:
        # one disk seek per file of the index, twice (for the groups, then for
        # the result), in every rescan, however few files were new. Now:
        #   dupv  quick hashes shared by two files, from the (kind, value) index
        #         alone, already in order (no sort);
        #   ids   their files; need: those of them without a full hash yet
        #         (in a rescan a few, the only ones the result can hold);
        #   grp   every file sharing a quick hash with a needed one: the only
        #         files whose size and copy the check below must read.
        live = _LIVE.replace("FROM files f NOT INDEXED", "FROM files f").format(
            extra=", p.value AS pv",
            join="JOIN hashes p ON p.file_id = f.id AND p.kind = 'partial'",
        ) + " AND f.id IN grp"
        sql = f"""
            WITH dupv AS (SELECT value FROM hashes WHERE kind = 'partial' GROUP BY value HAVING COUNT(*) > 1),
            ids AS MATERIALIZED (SELECT file_id FROM hashes WHERE kind = 'partial' AND value IN dupv
                                 ORDER BY file_id),
            need AS MATERIALIZED (SELECT file_id FROM ids WHERE NOT EXISTS (
                                      SELECT 1 FROM hashes b WHERE b.file_id = ids.file_id AND b.kind = 'blake3')),
            grp AS MATERIALIZED (SELECT file_id FROM hashes WHERE kind = 'partial' AND value IN (
                                     SELECT p.value FROM need JOIN hashes p
                                     ON p.file_id = need.file_id AND p.kind = 'partial')),
            live AS ({live}),
            keys AS (SELECT size, pv FROM live GROUP BY size, pv
                     HAVING COUNT(DISTINCT phys) > 1)
            SELECT live.* FROM live JOIN keys USING (size, pv)
            WHERE live.container_id = 0 {on_disk} AND live.id IN need
            ORDER BY live.disk, live.dev, live.inode
        """
        rows = conn.execute(sql, {"min": min_size, "disk": disk}).fetchall()  # SC5: placeholders only
        return _with_waiting_members(conn, _with_member_twins(conn, rows, min_size, disk), disk)
    return conn.execute(sql, {"min": min_size, "disk": disk}).fetchall()  # SC5: placeholders only


def _twins_checked(conn: sqlite3.Connection) -> list[str]:
    try:
        return list(db.get_settings(conn).get("member_twins_checked") or [])
    except sqlite3.Error:
        return []


def _enabled_disks(conn: sqlite3.Connection) -> set[str]:
    return {r[0] for r in conn.execute("SELECT DISTINCT disk FROM roots WHERE enabled = 1")}


def _twins_done(conn: sqlite3.Connection, disk: str | None, done: list[str] | None = None) -> bool:
    """True once ``disk`` (None: every disk, as the queue searches) had its
    once-only check. Every disk is done when "*" is noted or each enabled disk is."""
    done = _twins_checked(conn) if done is None else done
    if "*" in done or (disk is not None and disk in done):
        return True
    return disk is None and _enabled_disks(conn) <= set(done)


def _note_twins_checked(conn: sqlite3.Connection, *disks: str | None) -> None:
    done = _twins_checked(conn)
    new = [d or "*" for d in disks if not _twins_done(conn, d, done) and (d or "*") not in done]
    if new:
        db.set_settings(conn, {"member_twins_checked": [*done, *dict.fromkeys(new)]})


def _with_member_twins(conn: sqlite3.Connection, rows: list, min_size: int, disk: str | None) -> list:
    """Add the big files on disk whose only copy of the same size is inside an
    archive. A member has its BLAKE3 and no quick hash (since 0.47), so no
    quick hash is shared and the search above never picks such a file: a
    video on disk and in a Takeout showed as "not on disk yet" (2026-12-20).
    Small files got their BLAKE3 with their quick hash already.

    A rescan looks from the files it touched: new or changed files on disk
    that a member matches by size, and new members (a new archive) that a file
    on disk matches. A scan that looks at every file checks every big file on
    disk that has a quick hash and no BLAKE3, against the members' sizes
    (one look-up in the size index each)."""
    # A disk not checked this way yet (files hashed before 0.50) is checked in
    # full once, then narrowed like the rest (settings: member_twins_checked).
    narrowed = getattr(conn, "since", None) is not None and _twins_done(conn, disk)
    on_disk = "AND r.disk = :disk" if disk is not None else ""
    member_of_size = ("EXISTS (SELECT 1 FROM files m WHERE m.size = d.size AND m.container_id != 0 "
                      "AND m.state = 'present')")
    if narrowed:
        lone = f"""
            SELECT d.id FROM files d WHERE d.id IN ({dirty.TOUCHED_IDS}) AND d.container_id = 0
              AND d.state = 'present' AND d.size > :small AND {member_of_size}
            UNION
            SELECT d.id FROM files m CROSS JOIN files d ON d.size = m.size
            WHERE m.id IN ({dirty.TOUCHED_IDS}) AND m.container_id != 0 AND m.state = 'present'
              AND m.size > :small AND d.container_id = 0 AND d.state = 'present'"""
    else:
        # the quick-hashed files in id order (quick_ids), so the files table is read
        # front to back, never a seek per quick hash
        lone = f"""
            SELECT d.id FROM quick_ids p CROSS JOIN files d ON d.id = p.file_id
            WHERE d.container_id = 0 AND d.state = 'present' AND d.size > :small AND {member_of_size}"""
    quick = "" if narrowed else ("quick_ids AS MATERIALIZED (SELECT file_id FROM hashes WHERE kind = 'partial' "
                                 "ORDER BY file_id), ")
    sql = f"""
        WITH {quick}lone AS MATERIALIZED ({lone})
        SELECT f.id, f.size, f.dev, f.inode, f.mtime_ns, f.dir, f.name, f.container_id, {PHYS} AS phys,
               r.disk, r.path AS root_path
        FROM files f JOIN roots r ON r.id = f.root_id
        WHERE f.id IN lone AND f.state = 'present' AND r.enabled = 1 AND f.size >= :min AND f.container_id = 0
          {on_disk}
          AND EXISTS (SELECT 1 FROM hashes p WHERE p.file_id = f.id AND p.kind = 'partial')
          AND NOT EXISTS (SELECT 1 FROM hashes b WHERE b.file_id = f.id AND b.kind = 'blake3')"""
    extra = conn.execute(sql, {"min": min_size, "disk": disk, "small": SMALL}).fetchall()  # SC5: placeholders only
    if not narrowed:
        # A disk with nothing to read is checked now; one with files to read is
        # checked when its job reads them to the end (_hash_disk).
        if not extra:
            _note_twins_checked(conn, disk)
        elif disk is None:
            _note_twins_checked(conn, *sorted(_enabled_disks(conn) - {r["disk"] for r in extra}))
    if not extra:
        return rows
    have = {r["id"] for r in rows}
    out = list(rows) + [r for r in extra if r["id"] not in have]
    out.sort(key=lambda r: (r["disk"], r["dev"], r["inode"]))
    return out


# A member listed but not read (archives.may_defer) is read once another file
# has its size. In a rescan only the sizes of the touched files can have
# become shared; a size held by more than this many files was shared before
# (its members were read then), so it is not looked through.
WAITING_SIZE_FILES = 64


def _with_waiting_members(conn: sqlite3.Connection, rows: list, disk: str | None) -> list:
    """Add the archive members that were listed without being read (no other
    file had their size) and now share their size with another file: the
    full-hash step reads them from their zip (``a_*``: the zip's own row)."""
    on_disk = "AND r.disk = :disk" if disk is not None else ""
    if getattr(conn, "since", None) is not None:
        # the touched files' sizes, each looked up in the size index (at most
        # WAITING_SIZE_FILES + 1 entries a size), then those sizes' members
        pick = f"""
            sizes AS MATERIALIZED (SELECT DISTINCT t.size FROM files t
                                   WHERE t.id IN ({dirty.TOUCHED_IDS}) AND t.state = 'present' AND t.size > 0),
            few AS MATERIALIZED (SELECT size FROM sizes WHERE (SELECT COUNT(*) FROM (
                                     SELECT 1 FROM files o WHERE o.size = sizes.size AND o.state = 'present'
                                     LIMIT {WAITING_SIZE_FILES + 1})) BETWEEN 2 AND {WAITING_SIZE_FILES}),
            pick AS MATERIALIZED (SELECT m.id FROM few CROSS JOIN files m ON m.size = few.size
                                  WHERE m.state = 'present' AND m.container_id != 0 AND m.error IS NULL)"""
        where = "m.id IN pick"
    else:
        # every shared size, from the size index alone; then one pass over the
        # files table in id order (not a seek per file of a shared size)
        pick = """
            sizes AS MATERIALIZED (SELECT size FROM files WHERE state = 'present' AND size > 0
                                   GROUP BY size HAVING COUNT(*) > 1)"""
        where = "m.container_id != 0 AND m.state = 'present' AND m.error IS NULL AND m.size IN sizes"
    whole = "" if getattr(conn, "since", None) is not None else " NOT INDEXED"
    sql = f"""
        WITH {pick}
        SELECT m.id, m.size, a.dev, a.inode, m.mtime_ns, m.dir, m.name, m.container_id, 'm' || m.id AS phys,
               r.disk, r.path AS root_path, a.root_id AS a_root, a.dir AS a_dir, a.name AS a_name,
               a.size AS a_size, a.mtime_ns AS a_mtime
        FROM files m{whole} JOIN files a ON a.id = m.container_id JOIN roots r ON r.id = a.root_id
        WHERE {where} AND a.container_id = 0 AND a.state = 'present' AND r.enabled = 1 {on_disk}
          AND NOT EXISTS (SELECT 1 FROM hashes b WHERE b.file_id = m.id AND b.kind = 'blake3')"""
    waiting = conn.execute(sql, {"disk": disk}).fetchall()  # SC5: placeholders only
    if not waiting:
        return rows
    out = list(rows) + waiting
    out.sort(key=lambda r: (r["disk"], r["dev"], r["inode"], r["id"]))
    return out


def _inner_path(row) -> str:
    return f"{row['dir']}/{row['name']}" if row["dir"] else row["name"]


def _same_in_twins(conn: sqlite3.Connection, row) -> list[int]:
    """The same member, still unread, in zips with the same bytes as ``row``'s
    (archive_index.copy_twin copied it from there): read once, its hash goes to
    each. Same bytes as find_same knows them: same size and BLAKE3, or same
    size, quick hash and zip signature."""
    twins = [r[0] for r in conn.execute(
        """SELECT t.id FROM files t
           WHERE t.size = ? AND t.state = 'present' AND t.container_id = 0 AND t.id != ?
             AND (EXISTS (SELECT 1 FROM hashes x JOIN hashes y ON y.file_id = t.id AND y.kind = x.kind
                          AND y.value = x.value WHERE x.file_id = ? AND x.kind = 'blake3')
                  OR (EXISTS (SELECT 1 FROM hashes x JOIN hashes y ON y.file_id = t.id AND y.kind = x.kind
                              AND y.value = x.value WHERE x.file_id = ? AND x.kind = 'zip_sig')
                      AND EXISTS (SELECT 1 FROM hashes x JOIN hashes y ON y.file_id = t.id AND y.kind = x.kind
                                  AND y.value = x.value WHERE x.file_id = ? AND x.kind = 'partial')))""",
        (row["a_size"], row["container_id"], *(row["container_id"],) * 3))]
    out = []
    for t in twins:
        hit = conn.execute(
            """SELECT m.id FROM files t JOIN files m ON m.root_id = t.root_id AND m.dir = ? AND m.name = ?
                                                     AND m.container_id = t.id
               WHERE t.id = ? AND m.size = ? AND m.error IS NULL
                 AND NOT EXISTS (SELECT 1 FROM hashes b WHERE b.file_id = m.id AND b.kind = 'blake3')""",
            (row["dir"], row["name"], t, row["size"])).fetchone()
        if hit:
            out.append(hit[0])
    return out


# Filter by f.root_id (not r.disk) so SQLite skips other disks' rows before
# running correlated NOT EXISTS lookups in hashes/media.
_DISK = "AND f.root_id IN (SELECT id FROM roots WHERE enabled = 1 AND disk = ?)"


def _disk_arg(disk: str | None) -> list[str]:
    return [disk] if disk is not None else []


def _image_candidates(conn: sqlite3.Connection, min_size: int, disk: str | None = None) -> list[sqlite3.Row]:
    exts = sorted(IMAGE_HASH_EXTS)
    live = _LIVE.format(extra=", f.ext", join="")
    sql = f"""
        WITH live AS ({live} AND f.container_id = 0 AND f.ext IN ({",".join("?" * len(exts))})
                      AND f.size <= {MAX_IMAGE_BYTES} {_DISK if disk is not None else ""}{dirty.narrow(conn)})
        SELECT * FROM live
        WHERE NOT EXISTS (SELECT 1 FROM hashes h WHERE h.file_id = live.id AND h.kind IN ('img_exact', 'img_none'))
        ORDER BY live.disk, live.dev, live.inode
    """
    return conn.execute(sql.replace(":min", "?"), [min_size, *exts, *_disk_arg(disk)]).fetchall()


def _similar_candidates(conn: sqlite3.Connection, min_size: int, disk: str | None = None) -> list[sqlite3.Row]:
    exts = sorted(IMAGE_HASH_EXTS)
    live = _LIVE.format(extra=", f.ext", join="")
    sql = f"""
        WITH live AS ({live} AND f.container_id = 0 AND f.ext IN ({",".join("?" * len(exts))})
                      AND f.size <= {MAX_IMAGE_BYTES} {_DISK if disk is not None else ""}{dirty.narrow(conn)})
        SELECT * FROM live
        WHERE EXISTS (SELECT 1 FROM hashes h WHERE h.file_id = live.id AND h.kind = 'img_exact')
          AND NOT EXISTS (SELECT 1 FROM hashes h WHERE h.file_id = live.id AND h.kind IN ('phash', 'sim_none'))
        ORDER BY live.disk, live.dev, live.inode
    """
    return conn.execute(sql.replace(":min", "?"), [min_size, *exts, *_disk_arg(disk)]).fetchall()


def similar_threshold(settings: dict) -> int:
    try:
        return max(0, min(int(settings["similar_threshold"]), MAX_DISTANCE))
    except (TypeError, ValueError):
        return DEFAULT_THRESHOLD


def _metadata_candidates(conn: sqlite3.Connection, exts: set[str] | None = None,
                         disk: str | None = None) -> list[sqlite3.Row]:
    exts = sorted(exts if exts is not None else METADATA_EXTS)
    live = _LIVE.format(extra=", f.ext", join="")
    sql = f"""
        WITH live AS ({live} AND f.container_id = 0 AND f.ext IN ({",".join("?" * len(exts))})
                      {_DISK if disk is not None else ""}{dirty.narrow(conn)})
        SELECT * FROM live WHERE NOT EXISTS (SELECT 1 FROM media m WHERE m.file_id = live.id)
        ORDER BY live.disk, live.root_path, live.dir, live.name
    """
    return conn.execute(sql.replace(":min", "?"), [1, *exts, *_disk_arg(disk)]).fetchall()


def _metadata_disk(ctx: ScanContext, disk: str, phase: str, rows: list[sqlite3.Row], settings: dict) -> None:
    st, control = ctx.status, ctx.control
    conn = db.connect(ctx.db_path)
    st.disk(disk, state="reading metadata")
    try:
        with Reader() as reader:
            for i in range(0, len(rows), META_BATCH):
                control.checkpoint()
                batch = rows[i:i + META_BATCH]
                pace.spend(0, files=len(batch))  # ExifTool opens each file: the busy target counts them
                paths = {os.path.join(r["root_path"], r["dir"], r["name"]): r["id"] for r in batch}
                st.disk(disk, current=next(iter(paths)))
                found = reader.read(list(paths))
                now = time.time()
                with db.Tx(conn):
                    conn.executemany(
                        "INSERT OR REPLACE INTO media(file_id, mime, taken_at, camera, width, height, duration, "
                        "gps_lat, gps_lon, orientation, extracted_at, error) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                        [(fid, m.mime, m.taken_at, m.camera, m.width, m.height, m.duration, m.gps_lat,
                          m.gps_lon, m.orientation, now, m.error)
                         for p, fid in paths.items() for m in [found[p]]],
                    )
                st.add(disk, "done_files", len(batch))
        st.disk(disk, state="done", current="")
    finally:
        conn.close()


def _hash_disk(ctx: ScanContext, disk: str, phase: str, rows: list[sqlite3.Row], settings: dict) -> None:
    st, control = ctx.status, ctx.control
    conn = db.connect(ctx.db_path)
    threads = max(1, int(settings["hash_threads"]))
    flush_every = pace.flush_seconds(settings, ctx.index_on_array)  # results wait in memory, then one commit
    pending: list[tuple] = []
    errors: list[tuple] = []
    last_flush = time.monotonic()
    last_phys: tuple | None = None
    last_values: list[tuple[str, bytes]] = []
    # A backup catalog lists files by SHA-256 (backups.py): a file read in full
    # anyway (a small one by the quick hash, a big one by the full hash) whose
    # size a catalog lists gets one too, in the same read. Saved
    # only when a catalog holds it, so a hash row is written per match, not per file.
    catalogs = phase in ("hash_partial", "hash_full") and backups.any_catalog(conn)

    def flush() -> None:
        nonlocal pending, errors, last_flush
        if pending or errors:
            with db.Tx(conn):
                if any(k == "sha256" for _fid, k, _v in pending):
                    conn.execute("UPDATE backup_sets SET read_at = ?", (time.time(),))  # hints are due
                conn.executemany(
                    "INSERT OR REPLACE INTO hashes(file_id, kind, value) VALUES (?, ?, ?)", pending
                )
                dirty.note_values(conn, ((k, v) for _fid, k, v in pending))  # their groups are rebuilt at the end
                conn.executemany("UPDATE files SET error = ? WHERE id = ?", errors)
                conn.executemany(
                    "UPDATE files SET error = NULL WHERE id = ? AND error IS NOT NULL",
                    [(fid,) for fid in {p[0] for p in pending}],
                )
        pending, errors = [], []
        last_flush = time.monotonic()

    def maybe_flush() -> None:
        if len(pending) + len(errors) >= HASH_FLUSH_ROWS or time.monotonic() - last_flush > flush_every:
            flush()

    st.disk(disk, state={"hash_partial": "hashing", "hash_image": "reading photos",
                         "hash_similar": "reading photos"}.get(phase, "reading"))
    # archive members listed but not read until now (_with_waiting_members)
    waiting = [r for r in rows if r["container_id"]] if phase == "hash_full" else []
    if waiting:
        rows = [r for r in rows if not r["container_id"]]

    def read_waiting() -> None:
        done: set[int] = set()
        for _aid, group in itertools.groupby(waiting, key=lambda r: r["container_id"]):
            todo = []
            for r in group:
                if r["id"] in done:
                    st.add(disk, "done_files", 1)  # read with its twin already
                else:
                    todo.append(r)
            if not todo:
                continue
            control.checkpoint()
            a = todo[0]
            path = os.path.join(a["root_path"], a["a_dir"], a["a_name"])
            st.disk(disk, current=path)
            try:
                got = hash_members(path, Expected(a["a_size"], a["a_mtime"]),
                                   {_inner_path(r): r["size"] for r in todo}, control.checkpoint,
                                   on_bytes=lambda n: st.add(disk, "done_bytes", n))
            except FileChanged:
                st.log("warn", f"{path}: changed since it was indexed; the next scan reads it again")
                continue
            except (OSError, zipfile.BadZipFile, ArchiveTooLarge, ValueError) as e:
                st.log("warn", f"{path}: cannot read the files inside that now share a size with another file "
                               f"({type(e).__name__}: {e})")
                continue
            for r in todo:
                value = got[_inner_path(r)]
                if isinstance(value, bytes):
                    pending.append((r["id"], "blake3", value))
                    for twin in _same_in_twins(conn, r):
                        if twin not in done:
                            pending.append((twin, "blake3", value))
                            done.add(twin)
                else:
                    errors.append((value, r["id"]))
                    st.log("warn", f"{path}: {_inner_path(r)}: {value}")
                done.add(r["id"])
                st.add(disk, "done_files", 1)
            maybe_flush()

    try:
        for row in rows:
            control.checkpoint()
            phys = (row["dev"], row["inode"], row["size"], row["mtime_ns"])
            if phys == last_phys:
                # Hardlink to the file just hashed: same content, no second read.
                pending.extend((row["id"], k, v) for k, v in last_values)
                st.add(disk, "done_files", 1)
                maybe_flush()
                continue
            path = os.path.join(row["root_path"], row["dir"], row["name"])
            st.disk(disk, current=path)
            _reading.path, _reading.status = path, st
            exp = Expected(row["size"], row["mtime_ns"])
            try:
                if phase == "hash_similar":
                    values = list(similar_hashes(read_image_bytes(path, exp, control.checkpoint)).items())
                    st.add(disk, "done_bytes", row["size"])
                elif phase == "hash_image":
                    got = read_and_hash_image(path, row["ext"], exp, checkpoint=control.checkpoint,
                                              similar=bool(settings["similar_matching"]))
                    err = got.pop("img_error", None)
                    values = list(got.items()) + ([("img_none", err)] if err else [])
                    st.add(disk, "done_bytes", row["size"])
                elif phase == "hash_partial":
                    also = hashlib.sha256() if catalogs and backups.wants_sha256(conn, row["size"]) else None
                    part, full = partial_hash(path, exp, also=also)
                    values = [("partial", part)] + ([("blake3", full)] if full else [])
                    if full and also is not None and backups.in_a_catalog(conn, also.digest()):
                        values.append(("sha256", also.digest()))
                else:
                    also = hashlib.sha256() if catalogs and backups.wants_sha256(conn, row["size"]) else None
                    values = [(
                        "blake3",
                        full_hash(path, exp, threads,
                                  on_bytes=lambda n: st.add(disk, "done_bytes", n),
                                  checkpoint=control.checkpoint, also=also),
                    )]
                    if also is not None and backups.in_a_catalog(conn, also.digest()):
                        values.append(("sha256", also.digest()))
            except FileChanged:
                errors.append(("changed while reading; will retry next scan", row["id"]))
                st.log("warn", f"{path}: changed while reading; will retry next scan")
                last_phys = None
                maybe_flush()
                continue
            except NotAnImage as e:  # too large to hash as an image: exact hashes still follow
                values = [("img_none", str(e).encode())]
                pending.extend((row["id"], k, v) for k, v in values)
                last_phys = None
                st.add(disk, "done_files", 1)
                maybe_flush()
                continue
            except OSError as e:
                errors.append((f"{type(e).__name__}: {e.strerror or e}", row["id"]))
                st.log("warn", f"{path}: cannot read ({e.strerror or type(e).__name__})")
                last_phys = None
                maybe_flush()
                continue
            pending.extend((row["id"], k, v) for k, v in values)
            last_phys, last_values = phys, values
            st.add(disk, "done_files", 1)
            maybe_flush()
        read_waiting()
        flush()
        if phase == "hash_full":
            _note_twins_checked(conn, disk)  # read to the end: later scans look only from what they touched
        st.disk(disk, state="hashed", current="")
    finally:
        try:
            flush()
        finally:
            conn.close()


def _hash_files(kind: str, only: bool) -> str:  # ``kind``: a fixed name from this file, never input (SC5)
    """The ids of the files a group rebuild must read: those whose ``kind``
    hash another file shares (or, with ``only``, whose hash is in _only).

    2026-12-13: "Building duplicate groups › exact copies" ran a single
    query for 40+ minutes on a 2M-file index on an array disk. The plan
    walked the hash index in hash order and fetched each file by id in the
    same loop, one disk seek per file, and did it twice (for the groups, then
    for their members). The ids come from the hash index alone, and ``f.id IN
    cand`` reads the files once (``live`` is materialized) in id order, front
    to back. Temporary lists: file ids, plus one row per file to group
    (size, ext, copy, hash), the same rows the rebuild fetches anyway."""
    if only:  # _only and the hash index are both in hash order: one pass through each
        return f"SELECT h.file_id FROM _only o CROSS JOIN hashes h ON h.kind = '{kind}' AND h.value = o.v"
    return (f"SELECT file_id FROM hashes WHERE kind = '{kind}' AND value IN ("
            f"SELECT value FROM hashes WHERE kind = '{kind}' GROUP BY value HAVING COUNT(*) > 1)")


def rebuild_exact_groups(conn: sqlite3.Connection, min_size: int = 1, members: bool = True,
                         only: set[bytes] | None = None) -> dict:
    """Recompute the ``exact`` duplicate groups from stored BLAKE3 hashes.

    Archive members join groups, but only loose files count as reclaimable:
    a copy inside a zip cannot be deleted on its own, and the last loose
    copy is never counted because an archive also holds it. With the archive
    scanner off (``members=False``), archive members are left out.

    ``only``: rebuild just the groups of these BLAKE3 values (after a change
    touched a few files), reading them through the hash index instead of the
    whole index (issue #76).
    """
    if only is not None:
        _fill_only(conn, only)
    rows = conn.execute(
        f"""
        WITH cand AS MATERIALIZED ({_hash_files("blake3", only is not None)}),
        live AS MATERIALIZED (
            SELECT f.id, f.size, f.ext, f.container_id, {PHYS} AS phys, h.value
            FROM files f
            JOIN hashes h ON h.file_id = f.id AND h.kind = 'blake3'
            JOIN roots r ON r.id = f.root_id
            WHERE f.id IN cand
              AND f.state = 'present' AND r.enabled = 1 AND f.size >= :min AND (:members OR f.container_id = 0)
        ),
        keys AS (
            SELECT size, value FROM live GROUP BY size, value
            HAVING COUNT(DISTINCT phys) > 1
        )
        SELECT live.* FROM live JOIN keys USING (size, value) ORDER BY live.size, live.value, live.id
        """,
        {"min": min_size, "members": int(members)},
    ).fetchall()
    now = time.time()
    groups = wasted = files = 0
    with db.Tx(conn):
        if only is None:
            conn.execute("DELETE FROM groups WHERE method = 'exact'")
        else:
            conn.executemany("DELETE FROM groups WHERE method = 'exact' AND key = ?", [(v.hex(),) for v in only])
        for (size, value), members in itertools.groupby(rows, key=lambda r: (r["size"], r["value"])):
            members = list(members)
            copies = len({m["phys"] for m in members})
            loose = len({m["phys"] for m in members if m["container_id"] == 0})
            w = size * max(loose - 1, 0)
            cur = conn.execute(
                "INSERT INTO groups(method, key, size, file_count, copies, wasted, category, built_at) "
                "VALUES ('exact', ?, ?, ?, ?, ?, ?, ?)",
                (value.hex(), size, len(members), copies, w, group_category([m["ext"] for m in members]), now),
            )
            gid = cur.lastrowid
            conn.executemany(
                "INSERT INTO group_members(group_id, file_id) VALUES (?, ?)", [(gid, m["id"]) for m in members]
            )
            groups += 1
            wasted += w
            files += len(members)
    return {"groups": groups, "wasted": wasted, "files": files}


def _fill_only(conn: sqlite3.Connection, values: set[bytes]) -> None:
    """The hash values a partial rebuild reads, in a temporary table (no limit
    on how many, unlike placeholders)."""
    conn.execute("CREATE TEMP TABLE IF NOT EXISTS _only (v BLOB PRIMARY KEY) WITHOUT ROWID")
    conn.execute("DELETE FROM _only")
    conn.executemany("INSERT OR IGNORE INTO _only(v) VALUES (?)", [(v,) for v in values])


def _drop_groups(conn: sqlite3.Connection, method: str) -> dict:
    conn.execute("DELETE FROM groups WHERE method = ?", (method,))
    return {"groups": 0, "wasted": 0, "files": 0}


def rebuild_image_groups(conn: sqlite3.Connection, min_size: int = 1, members: bool = True,
                         only: set[bytes] | None = None) -> dict:
    """Recompute the ``image`` groups: photos with the same image data but
    different bytes (so their metadata differs). Groups whose members are all
    byte-identical are left to the ``exact`` method.

    Reclaimable space counts each physical copy once and keeps the largest
    file, which usually carries the most metadata.
    """
    if only is not None:
        _fill_only(conn, only)  # ``only``: these image-data hashes (issue #76)
    rows = conn.execute(
        f"""
        WITH cand AS MATERIALIZED ({_hash_files("img_exact", only is not None)}),
        live AS MATERIALIZED (
            SELECT f.id, f.size, f.ext, f.container_id, {PHYS} AS phys, i.value AS img, b.value AS full
            FROM files f
            JOIN hashes i ON i.file_id = f.id AND i.kind = 'img_exact'
            JOIN roots r ON r.id = f.root_id
            JOIN hashes b ON b.file_id = f.id AND b.kind = 'blake3'
            WHERE f.id IN cand
              AND f.state = 'present' AND r.enabled = 1 AND f.size >= :min AND (:members OR f.container_id = 0)
        ),
        keys AS (SELECT img FROM live GROUP BY img HAVING COUNT(DISTINCT full) > 1)
        SELECT live.* FROM live JOIN keys USING (img) ORDER BY live.img, live.size DESC, live.id
        """,
        {"min": min_size, "members": int(members)},
    ).fetchall()
    now = time.time()
    groups = wasted = files = 0
    with db.Tx(conn):
        if only is None:
            conn.execute("DELETE FROM groups WHERE method = 'image'")
        else:
            conn.executemany("DELETE FROM groups WHERE method = 'image' AND key = ?", [(v.hex(),) for v in only])
        for img, members in itertools.groupby(rows, key=lambda r: r["img"]):
            members = list(members)
            phys: dict[str, int] = {}
            loose: dict[str, int] = {}
            for m in members:
                phys[m["phys"]] = m["size"]
                if m["container_id"] == 0:
                    loose[m["phys"]] = m["size"]
            sizes = sorted(phys.values(), reverse=True)
            ls = sorted(loose.values(), reverse=True)
            w = sum(ls[1:])
            cur = conn.execute(
                "INSERT INTO groups(method, key, size, file_count, copies, wasted, category, built_at) "
                "VALUES ('image', ?, ?, ?, ?, ?, 'image', ?)",
                (img.hex(), sizes[0], len(members), len(phys), w, now),
            )
            conn.executemany(
                "INSERT INTO group_members(group_id, file_id) VALUES (?, ?)",
                [(cur.lastrowid, m["id"]) for m in members],
            )
            groups += 1
            wasted += w
            files += len(members)
    return {"groups": groups, "wasted": wasted, "files": files}
