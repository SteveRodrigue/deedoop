"""Keep the index in RAM, with a saved copy in appdata (``DEEDOOP_INDEX_RAM``).

Found on a 2M-file index on a slow array disk (2026-12-07): a page's time is
about the number of index pages not in memory divided by the ~150 the disk
reads per second. With the whole index in memory every page answered in under
a tenth of a second, also during a scan; from the disk after a restart, or
once a scan had pushed the index out of the page cache, the same pages took
seconds to minutes. A server with no SSD and no cache pool (Steve's) keeps
the index in a RAM folder instead: the host's ``/tmp`` on Unraid, mapped into
the container (for example ``/tmp/deedoop`` -> ``/ram``).

What is kept where:

* the index (``deedoop.db``) lives in the RAM folder and every page and job
  works on it there;
* the saved copy is ``/config/deedoop.db``. It is written with ``VACUUM INTO``
  (one read transaction, so writers never wait, and the copy comes out
  compact and in order) to a temporary file, synced, then renamed over the
  old copy, so a power cut during a save leaves the previous copy whole;
* the web database (account, sessions, security log, settings) stays in
  ``/config`` (db.WEB_HOME): it is small, and a password change must survive.

When it is saved: after every job, every ``index_save_minutes`` while a job
runs, hourly when something changed, and when the container stops (give it
time: ``--stop-timeout``). At a start the RAM copy is used when it is newer
than the saved one (the container restarted, the host did not); otherwise the
saved copy is copied into RAM first (the host restarted).

What a power cut can lose: what was indexed since the last save (the next scan
finds it again) and, for a change that was running, its journal since the last
save. Its files are still in the quarantine folder (``.deedoop-quarantine``)
on each disk, by path.
"""

from __future__ import annotations

import logging
import os
import shutil
import sqlite3
import threading
import time
from pathlib import Path

from . import db, pace
from .config import AppConfig

log = logging.getLogger("deedoop.ramindex")

SIDE_FILES = ("-wal", "-shm")
IDLE_SAVE_SECONDS = 3600
SPACE_MARGIN = 64 << 20


def _remove(path) -> None:
    """Delete one of deedoop's own index files, if there."""
    try:
        os.remove(path)  # noqa: TID251 - SC2 covers /mnt; this is the index in /config or the RAM folder
    except FileNotFoundError:
        pass


def _replace(src, dst) -> None:
    os.replace(src, dst)  # noqa: TID251 - SC2 covers /mnt; the index in /config or the RAM folder (config.py)


def _mtime(path: Path) -> float:
    """The last change of a database, its write-ahead log included."""
    best = 0.0
    for suffix in ("", *SIDE_FILES[:1]):
        try:
            best = max(best, os.stat(str(path) + suffix).st_mtime)
        except OSError:
            pass
    return best


def _size(path: Path) -> int:
    total = 0
    for suffix in ("", "-wal"):
        try:
            total += os.path.getsize(str(path) + suffix)
        except OSError:
            pass
    return total


def prepare(cfg: AppConfig) -> str:
    """Before the index is opened: put the newest copy in the RAM folder.
    Returns what was done, for the log. Nothing to do without ``index_ram``."""
    db.set_web_home(cfg.config_dir if cfg.index_ram is not None else None)
    if cfg.index_ram is None:
        return "off"
    ram, saved = cfg.db_path, cfg.saved_db_path
    cfg.index_ram.mkdir(parents=True, exist_ok=True)
    if not saved.exists():
        return "kept in RAM (new index)" if not ram.exists() else "kept in RAM"
    if ram.exists() and _mtime(ram) >= _mtime(saved):
        return "kept in RAM (newer than the saved copy)"
    need = _size(saved) * 2 + SPACE_MARGIN  # the copy, and room for it to grow and for its log
    free = shutil.disk_usage(cfg.index_ram).free
    if free < need:
        log.warning("The RAM folder %s has %.1f GB free; the index needs about %.1f GB. Copying it anyway; "
                    "give the container more RAM room or turn DEEDOOP_INDEX_RAM off.",
                    cfg.index_ram, free / 1e9, need / 1e9)
    started = time.monotonic()
    tmp = ram.with_name(ram.name + ".loading")
    shutil.copyfile(saved, tmp)
    if os.path.exists(str(saved) + "-wal"):  # left by a run with the index on the disk
        shutil.copyfile(str(saved) + "-wal", str(tmp) + "-wal")
    for suffix in SIDE_FILES:
        _remove(str(ram) + suffix)
    if os.path.exists(str(tmp) + "-wal"):
        _replace(str(tmp) + "-wal", str(ram) + "-wal")
    _replace(tmp, ram)
    return f"copied from appdata into RAM in {time.monotonic() - started:.0f} s"


class Saver:
    """Writes the saved copy; one save at a time, in its own thread."""

    def __init__(self, cfg: AppConfig):
        self.cfg = cfg
        self.enabled = cfg.index_ram is not None
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._quit = threading.Event()
        self._thread: threading.Thread | None = None
        self.last_saved: float | None = (_mtime(cfg.saved_db_path) or None) if self.enabled else None
        self.last_took = 0.0
        self.last_error = ""
        self.job_running = False
        self._due = False

    # -- when ---------------------------------------------------------------------

    def start(self) -> None:
        if not self.enabled or self._thread is not None:
            return
        self._thread = threading.Thread(target=self._loop, name="deedoop-ram-save", daemon=True)
        self._thread.start()

    def job_started(self) -> None:
        self.job_running = True

    def job_ended(self) -> None:
        """Every job ends with a save: a change's journal above all."""
        self.job_running = False
        self.request()

    def request(self) -> None:
        if self.enabled:
            self._due = True
            self._wake.set()

    def stop(self, final: bool = True) -> None:
        """At a stop: a last save, then the thread ends."""
        self._quit.set()
        self._wake.set()
        if self._thread is not None:
            self._thread.join(5)
        if final and self.enabled:
            self.save("the container stops")

    def _changed(self) -> bool:
        return self.last_saved is None or _mtime(self.cfg.db_path) > self.last_saved

    def _loop(self) -> None:
        pace.set_io_priority("gentle")  # this thread only: the save writes at idle priority
        while not self._quit.is_set():
            every = self.cfg.index_save_minutes * 60 if self.job_running else IDLE_SAVE_SECONDS
            self._wake.wait(min(every, 300))
            self._wake.clear()
            if self._quit.is_set():
                return
            age = time.time() - (self.last_saved or 0)
            if self._due or (age >= every and self._changed()):
                self._due = False
                if self._changed():
                    self.save("after a job" if not self.job_running else "while a job runs")

    # -- how ----------------------------------------------------------------------

    def save(self, why: str = "") -> bool:
        """``VACUUM INTO`` a temporary file next to the saved copy, sync it,
        rename it over the old copy. False (and a log line) when it could not."""
        if not self.enabled:
            return False
        with self._lock:
            saved = self.cfg.saved_db_path
            tmp = saved.with_name(saved.name + ".saving")
            size = _size(self.cfg.db_path)
            free = shutil.disk_usage(saved.parent).free
            if free + _size(saved) < size + SPACE_MARGIN:
                self.last_error = f"not enough space in appdata ({free / 1e9:.1f} GB free, {size / 1e9:.1f} GB needed)"
                log.warning("Could not save the index from RAM: %s", self.last_error)
                return False
            started = time.monotonic()
            try:
                _remove(tmp)
                conn = db.connect(self.cfg.db_path)
                try:
                    # SC5: the target is deedoop's own path, not from a request; quotes doubled.
                    conn.execute("VACUUM INTO '{}'".format(str(tmp).replace("'", "''")))
                finally:
                    conn.close()
                fd = os.open(tmp, os.O_RDONLY)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
                for suffix in SIDE_FILES:  # an old log next to the copy would be read into it
                    _remove(str(saved) + suffix)
                _replace(tmp, saved)
                dfd = os.open(saved.parent, os.O_RDONLY)
                try:
                    os.fsync(dfd)
                finally:
                    os.close(dfd)
            except (OSError, sqlite3.Error) as e:
                self.last_error = f"{type(e).__name__}: {e}"
                log.warning("Could not save the index from RAM (%s); the previous copy is kept", self.last_error)
                try:
                    _remove(tmp)
                except OSError:
                    pass
                return False
            self.last_saved, self.last_took, self.last_error = time.time(), time.monotonic() - started, ""
            log.info("Saved the index from RAM to %s in %.0f s%s", saved, self.last_took, f" ({why})" if why else "")
            return True
