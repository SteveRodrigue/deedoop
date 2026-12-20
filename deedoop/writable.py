"""Which folders under /mnt deedoop may change (writable folders).

On Unraid, ``/mnt`` stays read-only. To let deedoop change files, the admin
adds extra read/write paths to the container, each mapped to the same path
inside, on disk paths such as ``/mnt/disk1/Photos``. This module reads the
container's mount table and answers, for any path, whether it is inside one
of those writable folders and which one.

Why the mount and not just the disk: Linux refuses ``rename()`` and
``link()`` between two mounts, even two bind mounts of the same disk (EXDEV).
So a quarantine, a hardlink and a plain move all need both ends in the same
mount, and this module is what the planner asks (SC2).

Mounts under ``/mnt/user`` and ``/mnt/user0`` are never writable folders:
they are Unraid's share layer (shfs), which shows the same file as the disk
path. deedoop works on disk paths only; changing a file through both names
can truncate it.

Without any mount at or below ``/mnt`` in the table (tests, or a run outside
Docker where ``/mnt`` is a plain folder), ``/mnt`` itself counts as one mount,
writable when it is not read-only and the process may write to it.
"""

from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path

MOUNTINFO = "/proc/self/mountinfo"
SHARE_LAYER = ("user", "user0")
"""Folders right under /mnt that are Unraid's share layer, never writable folders."""
_CACHE_SECONDS = 5.0


@dataclass(frozen=True)
class Mount:
    point: str
    rw: bool
    fstype: str = ""


def _unescape(s: str) -> str:
    # The kernel writes space, tab, newline and backslash in mount points as \040 etc.
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), s)


def parse_mountinfo(text: str) -> list[Mount]:
    """Mounts from ``/proc/self/mountinfo`` text: mount point, read-write, fs type."""
    out = []
    for line in text.splitlines():
        left, sep, right = line.partition(" - ")
        f = left.split()
        if not sep or len(f) < 6:
            continue
        opts = set(f[5].split(","))
        r = right.split()
        out.append(Mount(_unescape(f[4]), "rw" in opts and "ro" not in opts, r[0] if r else ""))
    return out


def read_mountinfo() -> str:
    try:
        with open(MOUNTINFO, encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return ""


def _under(path: str, base: str) -> bool:
    base = base.rstrip("/") or "/"
    return path == base or path.startswith(base + "/") or base == "/"


def _can_write(path: str) -> bool:
    try:
        return not (os.statvfs(path).f_flag & os.ST_RDONLY) and os.access(path, os.W_OK | os.X_OK)
    except OSError:
        return False


@dataclass
class Folder:
    path: str
    ok: bool
    """Usable: read-write in the table and the process may write there."""
    reason: str = ""
    """Why a read-write mount is not usable (share layer, not writable by this user)."""


@dataclass
class WritableMap:
    """The mounts under /mnt and which of them deedoop may change."""

    mnt: str
    mounts: list[Mount] = field(default_factory=list)
    folders: list[Folder] = field(default_factory=list)
    """Every read-write mount under /mnt, usable or not, shortest path first."""

    @property
    def usable(self) -> list[str]:
        return [f.path for f in self.folders if f.ok]

    @property
    def any(self) -> bool:
        return bool(self.usable)

    @property
    def broad(self) -> bool:
        """The whole of /mnt is writable: works, but wider than needed."""
        return self.mnt in self.usable

    def mount_of(self, path: str) -> str:
        """The mount point holding ``path`` (the deepest one above it), or ``""`` outside ``self.mnt``."""
        if not path or not _under(path, self.mnt):
            return ""
        best = ""
        for m in self.mounts:
            if _under(path, m.point) and len(m.point) > len(best):
                best = m.point
        return best or self.mnt

    def folder_of(self, path: str) -> str | None:
        """The writable folder (mount point) ``path`` is in, or None if read-only there."""
        if self._in_share_layer(path):
            return None
        mp = self.mount_of(path)
        return mp if mp in self.usable else None

    def writable(self, path: str) -> bool:
        return self.folder_of(path) is not None

    def same_folder(self, a: str, b: str) -> bool:
        """``a`` and ``b`` are in the same writable folder, so a rename or a hardlink works."""
        fa = self.folder_of(a)
        return fa is not None and fa == self.folder_of(b)

    def _in_share_layer(self, path: str) -> bool:
        return any(_under(path, f"{self.mnt}/{s}") for s in SHARE_LAYER)


_cache: dict[str, tuple[float, WritableMap]] = {}


def scan(mnt: Path | str, text: str | None = None) -> WritableMap:
    """Build the map from the mount table (``text``, or the real one)."""
    root = os.path.normpath(str(mnt))
    all_mounts = parse_mountinfo(read_mountinfo() if text is None else text)
    below = [m for m in all_mounts if _under(m.point, root) and m.point != "/" or m.point == root]
    if not any(m.point == root for m in below):
        # /mnt is a plain folder on a bigger mount: treat it as one mount.
        below.insert(0, Mount(root, _can_write(root)))
    # The last entry for a mount point wins (mounted over).
    seen: dict[str, Mount] = {}
    for m in below:
        seen[m.point] = m
    mounts = sorted(seen.values(), key=lambda m: (len(m.point), m.point))
    wm = WritableMap(root, mounts)
    for m in mounts:
        if not m.rw:
            continue
        if wm._in_share_layer(m.point) or m.fstype.startswith("fuse.shfs"):
            wm.folders.append(Folder(m.point, False, "Unraid share layer: use the disk paths (/mnt/diskN/…) instead"))
        elif not _can_write(m.point):
            wm.folders.append(Folder(m.point, False, "read-write, but not writable by deedoop's user (nobody, 99:100)"))
        else:
            wm.folders.append(Folder(m.point, True))
    return wm


def current(mnt: Path | str) -> WritableMap:
    """The map, re-read at most every few seconds."""
    key = str(mnt)
    hit = _cache.get(key)
    now = time.monotonic()
    if hit and now - hit[0] < _CACHE_SECONDS:
        return hit[1]
    wm = scan(mnt)
    _cache[key] = (now, wm)
    return wm


def forget() -> None:
    _cache.clear()
