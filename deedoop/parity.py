"""Unraid's parity checks, parity syncs, data rebuilds and disk clears.

While Unraid works through the whole array, a scan or a change from deedoop
slows it down and is slowed down in turn: both read every disk, and every
write deedoop makes (to the index on an array disk, or a move) also updates
parity. So by default jobs wait while such an operation runs and carry on by
themselves when it ends (``worker.py``; Setup, "Unraid parity checks").

Unraid writes the array state to ``/var/local/emhttp/var.ini`` (a RAM disk:
reading it never spins a disk up). The container sees it only when the
template mounts ``/var/local/emhttp`` read-only; without it deedoop simply
doesn't know and never waits. The fields, as Unraid's own web UI reads them
(webgui, ``ArrayOperation.page`` and ``nchan/parity_list``):

- ``mdResyncPos`` > 0: an operation is under way, at this position.
- ``mdResync``: non-zero while it runs, 0 when it is paused (Unraid's Pause
  button, or the Parity Check Tuning plugin outside its hours).
- ``mdResyncSize``: its total size, in the same 1 KiB units as the position.
- ``mdResyncAction``: ``check P`` / ``check P Q`` (parity check), ``check``
  alone (read check, no parity disk), ``recon P`` / ``recon Q`` (parity sync),
  ``recon D3`` (data rebuild), ``clear`` (clearing a new disk).

The file also holds the Unraid web UI's own CSRF token and other settings.
deedoop keeps only the four fields above and drops every other line as it reads
(SC8): nothing else from the file is stored, logged or shown.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from .config import env

DEFAULT_PATH = Path("/var/local/emhttp/var.ini")
MAX_BYTES = 256 * 1024  # var.ini is a few KB; never read more than this (SC7)
FIELDS = ("mdResync", "mdResyncPos", "mdResyncSize", "mdResyncAction")

MISSING = "missing"        # not mounted: deedoop can't tell, so it never waits
UNREADABLE = "unreadable"  # mounted, but not a file deedoop can read or understand
IDLE = "idle"              # read: nothing under way
BUSY = "busy"              # read: an operation is under way (running or paused by Unraid)


@dataclass(frozen=True)
class Operation:
    kind: str    # check, read-check, sync, rebuild, clear, other
    label: str   # the words for the screen: "Parity check"
    running: bool  # False: Unraid paused it itself
    pct: float | None

    def as_dict(self) -> dict:
        return {"kind": self.kind, "label": self.label, "running": self.running, "pct": self.pct}


@dataclass(frozen=True)
class ArrayState:
    state: str
    op: Operation | None = None

    @property
    def running(self) -> bool:
        """An operation is under way and Unraid is not pausing it."""
        return self.op is not None and self.op.running


def path() -> Path:
    """``DEEDOOP_UNRAID_VAR`` (a test or an unusual mount), else Unraid's own path."""
    raw = (env("UNRAID_VAR") or "").strip()
    return Path(raw) if raw and Path(raw).is_absolute() else DEFAULT_PATH


def parse(text: str) -> dict[str, str]:
    """``key="value"`` lines; keeps only :data:`FIELDS`, every other line is dropped unread."""
    out: dict[str, str] = {}
    for line in text.splitlines():
        key, sep, value = line.partition("=")
        key = key.strip()
        if sep and key in FIELDS:
            out[key] = value.strip().strip('"')[:64]
    return out


def _int(value: str | None) -> int:
    try:
        return int(value or 0)
    except ValueError:
        return 0


def classify(action: str) -> tuple[str, str]:
    words = action.split()
    first = words[0] if words else ""
    if first == "check":
        return ("check", "Parity check") if len(words) > 1 else ("read-check", "Read check")
    if first == "recon":
        if len(words) > 1 and words[1] in ("P", "Q"):
            return "sync", "Parity sync"
        return "rebuild", "Data rebuild"
    if first == "clear":
        return "clear", "Disk clear"
    return "other", "Array operation"


def state_of(fields: dict[str, str]) -> ArrayState:
    pos = _int(fields.get("mdResyncPos"))
    if "mdResyncPos" not in fields and "mdResync" not in fields:
        return ArrayState(UNREADABLE)
    if pos <= 0:
        return ArrayState(IDLE)  # a stale action string stays after an operation ends
    size = _int(fields.get("mdResyncSize"))
    kind, label = classify(fields.get("mdResyncAction", ""))
    pct = round(min(100.0, 100.0 * pos / size), 1) if size > 0 else None
    return ArrayState(BUSY, Operation(kind, label, _int(fields.get("mdResync")) != 0, pct))


def read(where: Path | None = None) -> ArrayState:
    """The array state now. Never raises: a missing or odd file means "can't tell"."""
    where = where or path()
    try:
        with open(where, "rb") as f:
            raw = f.read(MAX_BYTES + 1)
    except FileNotFoundError:
        return ArrayState(MISSING)
    except OSError:
        return ArrayState(UNREADABLE)
    if len(raw) > MAX_BYTES:
        return ArrayState(UNREADABLE)
    return state_of(parse(raw.decode("utf-8", "replace")))
