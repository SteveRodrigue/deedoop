"""Disk and CPU benchmark that proposes the parallel-disk settings.

1. Hash speed: BLAKE3 over an in-memory buffer, one thread and all cores.
2. Each disk alone: sequential reads of large sample files.
3. Growing combinations: the first 2, 3, ... disks read at the same time.

When reading k disks together still gives at least 80% of the sum of their
solo speeds, the controller and CPU keep up and k disks in parallel is worth
it. The fastest setting is the largest such k (capped by CPU cores), and full
speed proposes it.

A gentle scan keeps each disk about ``busy_target_pct`` busy (50% by default,
see pace.py), so it reads each disk at about that share of its solo speed.
At that pace more disks fit: the proposal is every disk whose half-speed
reads, added up, stay within 80% of the most the controller delivered in the
benchmark and of what the CPU can hash (a user: "scanning all disks at
50% would be no worse than 2 disks at full speed"). A gentle scan with a fixed
MB/s cap, or a result saved before the busy target, reads at most
``pace.SHARED_MAX_DISKS`` disks at once. Nothing is written to the disks; the
page cache is dropped for the sample files before each read so the numbers
are real disk reads.
"""

from __future__ import annotations

import math
import os
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

import blake3

from . import pace
from .control import Control
from .discovery import natural_key

MIN_SAMPLE_FILE = 4 * 1024 * 1024
CHUNK = 4 * 1024 * 1024
EFFICIENCY = 0.80


@dataclass
class BenchConfig:
    seconds_per_test: float = 8.0
    bytes_per_test: int = 1024 * 1024 * 1024
    max_combo: int = 8
    max_entries_visited: int = 20000
    min_sample_file: int = MIN_SAMPLE_FILE


@dataclass
class DiskSample:
    disk: str
    files: list[str] = field(default_factory=list)
    bytes: int = 0


def find_samples(disk: str, paths: list[str], cfg: BenchConfig, want: int) -> DiskSample:
    sample = DiskSample(disk)
    visited = 0
    stack = list(paths)
    while stack and sample.bytes < want and visited < cfg.max_entries_visited:
        d = stack.pop()
        try:
            with os.scandir(d) as it:
                for e in it:
                    visited += 1
                    try:
                        if e.is_dir(follow_symlinks=False):
                            if not e.name.startswith("."):
                                stack.append(e.path)
                        elif e.is_file(follow_symlinks=False):
                            size = e.stat(follow_symlinks=False).st_size
                            if size >= cfg.min_sample_file:
                                sample.files.append(e.path)
                                sample.bytes += size
                    except OSError:
                        continue
        except OSError:
            continue
    return sample


def _drop(path: str) -> None:
    try:
        fd = os.open(path, os.O_RDONLY)
        try:
            os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
        finally:
            os.close(fd)
    except (OSError, AttributeError):
        pass


def read_test(sample: DiskSample, cfg: BenchConfig, control: Control | None) -> tuple[int, float]:
    """Read the sample files sequentially until the byte or time budget is spent."""
    for f in sample.files:
        _drop(f)
    total = 0
    start = time.monotonic()
    deadline = start + cfg.seconds_per_test
    for f in sample.files:
        try:
            fd = os.open(f, os.O_RDONLY)
        except OSError:
            continue
        try:
            while True:
                if control:
                    control.checkpoint()
                b = os.read(fd, CHUNK)
                if not b:
                    break
                total += len(b)
                if total >= cfg.bytes_per_test or time.monotonic() >= deadline:
                    break
        finally:
            try:
                os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
            except (OSError, AttributeError):
                pass
            os.close(fd)
        if total >= cfg.bytes_per_test or time.monotonic() >= deadline:
            break
    return total, max(time.monotonic() - start, 1e-6)


def hash_speed(threads: int, size: int = 256 * 1024 * 1024) -> float:
    buf = os.urandom(16 * 1024 * 1024)
    h = blake3.blake3(max_threads=threads) if threads > 1 else blake3.blake3()
    start = time.monotonic()
    done = 0
    while done < size:
        h.update(buf)
        done += len(buf)
    return done / max(time.monotonic() - start, 1e-6)


def mbps(b: float) -> float:
    return round(b / 1e6, 1)


def run_benchmark(disk_paths: dict[str, list[str]], cfg: BenchConfig | None = None,
                  control: Control | None = None, progress=None) -> dict:
    """``disk_paths`` maps a disk name to the folders to sample on it."""
    cfg = cfg or BenchConfig()
    cpus = os.cpu_count() or 1
    say = progress or (lambda **kw: None)

    say(step="Measuring hash speed")
    h1 = hash_speed(1)
    hn = hash_speed(cpus) if cpus > 1 else h1

    samples: list[DiskSample] = []
    skipped: list[dict] = []
    for disk, paths in disk_paths.items():
        say(step=f"Finding sample files on {disk}")
        s = find_samples(disk, paths, cfg, want=cfg.bytes_per_test)
        if s.files:
            samples.append(s)
        else:
            skipped.append({"disk": disk, "reason": "no files of 4 MB or more found"})

    solo: dict[str, float] = {}
    for s in samples:
        say(step=f"Reading {s.disk} alone")
        n, secs = read_test(s, cfg, control)
        solo[s.disk] = n / secs

    combos = []
    k_max = min(len(samples), cfg.max_combo)
    for k in range(2, k_max + 1):
        group = samples[:k]
        say(step=f"Reading {k} disks at once")
        with ThreadPoolExecutor(max_workers=k) as pool:
            results = list(pool.map(lambda s: read_test(s, cfg, control), group))
        agg = sum(n for n, _ in results) / max(secs for _, secs in results)
        expected = sum(solo[s.disk] for s in group)
        combos.append({
            "disks": [s.disk for s in group],
            "aggregate_mbps": mbps(agg),
            "sum_of_solo_mbps": mbps(expected),
            "efficiency": round(agg / expected, 2) if expected else 0,
        })

    best_k = 1
    for c in combos:
        if c["efficiency"] >= EFFICIENCY and len(c["disks"]) <= cpus:
            best_k = len(c["disks"])
        else:
            break
    fastest = max(solo.values(), default=0.0)
    threads = 1 if fastest <= h1 * 0.8 else min(cpus, math.ceil(fastest / max(h1 * 0.8, 1)))

    if not samples:
        note = "No disk had files large enough to measure; keep single-disk mode."
    elif best_k == 1:
        note = ("Reading disks together did not add throughput (controller, bus or CPU limit), "
                "so one disk at a time is best.")
    else:
        note = (f"{best_k} disks read together kept at least {int(EFFICIENCY * 100)}% of their solo speed, "
                f"so at full speed parallel mode with {best_k} disks should scan about {best_k}x faster.")
    measured = [solo[s.disk] for s in samples]
    capacity = max([*measured, *(c["aggregate_mbps"] * 1e6 for c in combos)], default=0.0)

    return {
        "created_at": time.time(),
        "cpus": cpus,
        "hash_mbps_1_thread": mbps(h1),
        "hash_mbps_all_threads": mbps(hn),
        "solo": [{"disk": d, "mbps": mbps(v)} for d, v in solo.items()],
        "combos": combos,
        "skipped": skipped,
        "proposal": {
            "disk_mode": "parallel" if best_k > 1 else "single",
            "parallel_disks": max(best_k, 2),  # the fastest; see for_pace()
            "fastest_disks": best_k,
            "hash_threads": threads,
            # for the gentle proposal, worked out for the busy target saved at the time (see for_pace)
            "solo_mbps": [mbps(v) for v in measured],
            "capacity_mbps": mbps(capacity),
            "hash_mbps": mbps(hn),
            "cpus": cpus,
        },
        "note": note,
    }


def disk_paths_for_benchmark(conn, disks) -> dict[str, list[str]]:
    """Sample from the selected roots; fall back to every listed disk."""
    out: dict[str, list[str]] = {}
    for r in conn.execute("SELECT disk, path FROM roots WHERE enabled = 1 ORDER BY path"):
        out.setdefault(r["disk"], []).append(r["path"])
    if not out:
        for d in disks:
            if d.kind in ("array", "pool", "folder"):
                out[d.name] = [str(d.path)]
    return dict(sorted(out.items(), key=lambda kv: natural_key(kv[0])))


# -- comparing a proposal with the Disk mode settings --------------------------

MODE_LABELS = {"single": "One disk at a time", "parallel": "Parallel"}


def shared_disks(proposal: dict, target_pct: int) -> int | None:
    """How many disks a gentle scan reads at once when each is kept about
    ``target_pct`` busy: the most whose reads at that share of their solo
    speed add up to no more than ``EFFICIENCY`` of the most the controller
    delivered and of what the CPU hashes on all cores. None for a result
    saved before the busy target, which lacks the numbers."""
    solo = proposal.get("solo_mbps")
    capacity = proposal.get("capacity_mbps")
    if not solo or not capacity:
        return None
    cpu = float(proposal.get("hash_mbps") or 0) or math.inf
    cores = int(proposal.get("cpus") or len(solo))
    share = target_pct / 100
    k = 0
    for n in range(1, min(len(solo), cores) + 1):
        need = share * sum(float(x) for x in solo[:n])
        if need > EFFICIENCY * float(capacity) or need > EFFICIENCY * cpu:
            break
        k = n
    return max(k, 1)


def for_pace(proposal: dict, settings: dict) -> dict:
    """The proposal for the scan pace in ``settings``. Full speed reads every
    disk the benchmark found worth it; gentle with the busy target as many as
    ``shared_disks`` allows; gentle with a fixed cap (or a result without the
    numbers) at most ``pace.SHARED_MAX_DISKS``. Results saved before v0.12
    have no ``fastest_disks``: their ``parallel_disks`` was the fastest.
    ``shared`` says how the gentle number was found, for Setup."""
    fastest = int(proposal.get("fastest_disks") or proposal.get("parallel_disks", 2))
    target = pace.busy_target(settings)
    k_busy = shared_disks(proposal, target) if target else None
    if k_busy is not None:
        out = {**proposal, "shared": {"target": target, "disks": k_busy,
                                       "fastest": fastest if proposal.get("disk_mode") == "parallel" else 1}}
        if k_busy < 2:
            return {**out, "disk_mode": "single"}
        return {**out, "disk_mode": "parallel", "parallel_disks": k_busy}
    if proposal.get("disk_mode") != "parallel":
        return dict(proposal)
    k = fastest if pace.pace_of(settings) == "full" else min(fastest, pace.SHARED_MAX_DISKS)
    if k < 2:
        return {**proposal, "disk_mode": "single"}
    return {**proposal, "parallel_disks": k}


def disk_mode_view(s: dict) -> dict[str, object]:
    """Disk mode settings as the scan uses them. In single mode the saved
    'parallel_disks' number is kept for later but not used, so one disk is read."""
    parallel = s.get("disk_mode") == "parallel"
    return {"mode": MODE_LABELS["parallel" if parallel else "single"],
            "disks": int(s.get("parallel_disks", 2)) if parallel else 1,
            "threads": int(s.get("hash_threads", 1))}


ROW_LABELS = (("mode", "Disk mode"), ("disks", "Disks read at once"), ("threads", "Hash threads per large file"))


def compare(settings: dict, proposal: dict) -> list[dict[str, object]]:
    """One row per Disk mode setting: what is saved now, what the benchmark
    proposes, and whether applying it would change that setting."""
    now, new = disk_mode_view(settings), disk_mode_view(proposal)
    return [{"key": k, "label": label, "current": now[k], "proposed": new[k], "changed": now[k] != new[k]}
            for k, label in ROW_LABELS]


def proposal_settings(proposal: dict) -> dict[str, object]:
    """The settings that applying a proposal writes. A one-disk-at-a-time
    proposal leaves the saved parallel disk count alone, so switching back to
    parallel later finds the number the admin chose."""
    out: dict[str, object] = {"disk_mode": "parallel" if proposal.get("disk_mode") == "parallel" else "single",
                              "hash_threads": max(1, min(int(proposal.get("hash_threads", 1)), 64))}
    if out["disk_mode"] == "parallel":
        out["parallel_disks"] = max(2, min(int(proposal.get("parallel_disks", 2)), 32))
    return out
