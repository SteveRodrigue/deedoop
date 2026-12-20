"""What deedoop itself did, outside any job: the "deedoop itself" entry of
the Log page.

Jobs have their own log (``scan_log``, see heartbeat.py). Work that runs
outside a job (upgrading the database at start-up, folding a large
write-ahead log, compacting the index, dropping what is gone, a job's
process dying) only reached the container log. The last :data:`KEEP` lines
of it are kept here, in memory: nothing is written to the index for them
(it often sits on an array disk), and they start again with each start.

Only the modules in :data:`SOURCES` are kept. The sign-in and web modules
stay out, so this page never shows a setup code or a user name (SC8), even
though it is only shown to the signed-in admin.
"""

from __future__ import annotations

import collections
import logging
import threading

KEEP = 500
MESSAGE_MAX = 4000  # a stack trace after a stall is long; it still has to fit
SOURCES = ("deedoop.compact", "deedoop.db", "deedoop.startup", "deedoop.worker", "deedoop.prune",
           "deedoop.parity", "deedoop.pace", "deedoop.indexpace", "deedoop.restarts", "deedoop.tls",
           "deedoop.queue")


def _level(no: int) -> str:
    return "error" if no >= logging.ERROR else "warn" if no >= logging.WARNING else "info"


class RingHandler(logging.Handler):
    def __init__(self, keep: int = KEEP) -> None:
        super().__init__(logging.INFO)
        self._lines: collections.deque[tuple[float, str, str]] = collections.deque(maxlen=keep)
        self._lines_lock = threading.Lock()

    def emit(self, record: logging.LogRecord) -> None:
        if not record.name.startswith(SOURCES):
            return
        try:
            text = record.getMessage()
            if record.exc_info:
                text += "\n" + logging.Formatter().formatException(record.exc_info)
            # Printable characters and line breaks only (a path may hold anything).
            text = "".join(ch if ch.isprintable() or ch == "\n" else "?" for ch in text)[:MESSAGE_MAX]
            with self._lines_lock:
                self._lines.append((record.created, _level(record.levelno), text))
        except Exception:  # noqa: BLE001 - logging must never break the app
            self.handleError(record)

    def lines(self, levels: tuple[str, ...] = ("info", "progress", "warn", "error")) -> list[dict]:
        with self._lines_lock:
            return [{"at": at, "level": lv, "message": m} for at, lv, m in self._lines if lv in levels]


_handler: RingHandler | None = None
_install_lock = threading.Lock()


def install() -> RingHandler:
    """Start keeping lines (once per process). The ``deedoop`` logger lets
    INFO through even where the root logger is set higher."""
    global _handler
    with _install_lock:
        if _handler is None:
            _handler = RingHandler()
            logger = logging.getLogger("deedoop")
            logger.addHandler(_handler)
            if logger.getEffectiveLevel() > logging.INFO:
                logger.setLevel(logging.INFO)
        return _handler


def lines(levels: tuple[str, ...] = ("info", "progress", "warn", "error")) -> list[dict]:
    return install().lines(levels)
