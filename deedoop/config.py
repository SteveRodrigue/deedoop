"""Process-level configuration, read from environment variables.

Everything the user changes at runtime (shares, exclusions, disk mode,
schedule, who may see what) lives in the database ``settings`` table
instead; see ``db.py``.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

# Inside the container deedoop must listen on every interface so that Docker's
# port mapping reaches it; the Unraid template decides what is exposed.
ALL_INTERFACES = "0.0.0.0"  # noqa: S104


@dataclass(frozen=True)
class AppConfig:
    config_dir: Path
    """Writable directory for the index database (``/config`` in Docker)."""
    mnt: Path
    """Where the host's ``/mnt`` is mounted, read-only (``/mnt`` in Docker)."""
    host: str = ALL_INTERFACES
    port: int = 8080
    admin_password: str | None = field(default=None, repr=False)
    """First run only: creates the admin account with this password. Ignored once an admin exists.
    ``DEEDOOP_ADMIN_PASSWORD``, or the old ``DEEDOOP_PASSWORD`` from before M6.5."""
    legacy_password_set: bool = False
    """``DEEDOOP_PASSWORD`` (basic auth before M6.5) is still set; the UI asks to remove it."""
    trusted_proxies: tuple[str, ...] = ()
    """Addresses or networks of reverse proxies whose X-Forwarded-For/-Proto headers are believed."""
    https: bool = False
    """Serve HTTPS on the web UI port (``DEEDOOP_HTTPS=on``); see ``tls.py``."""
    tls_cert: Path = Path("/config/tls/cert.pem")
    tls_key: Path = Path("/config/tls/key.pem")
    tls_names: tuple[str, ...] = ()
    """Extra host names and addresses for the self-signed certificate (``DEEDOOP_TLS_NAMES``)."""

    thumbs: Path | None = None
    """Thumbnail and poster cache (``DEEDOOP_THUMBS``); default ``/config/thumbs``.
    ``/tmp/deedoop-thumbs`` keeps it in RAM, off the array, rebuilt after a restart."""
    thumb_cache_mb: int = 1024
    """The cache's size limit (``DEEDOOP_THUMB_CACHE_MB``); the oldest go first beyond it."""

    index_ram: Path | None = None
    """A folder in RAM for the index (``DEEDOOP_INDEX_RAM``, for example ``/ram``
    mapped to the host's ``/tmp/deedoop``): see ramindex.py. The copy in
    ``config_dir`` is then the saved one."""
    index_save_minutes: int = 60
    """While a job runs, the index kept in RAM is saved to appdata this often
    (``DEEDOOP_INDEX_SAVE_MINUTES``); also after every job and at a stop."""

    @property
    def db_path(self) -> Path:
        """The index the app works on: in RAM when ``index_ram`` is set."""
        if self.index_ram is not None:
            return self.index_ram / "deedoop.db"
        return self.saved_db_path

    @property
    def saved_db_path(self) -> Path:
        return self.config_dir / "deedoop.db"

    @property
    def thumbs_dir(self) -> Path:
        # SC2: deedoop writes nothing on /mnt outside safepath, so a cache path
        # there (or a relative one) is ignored and the default is used.
        t = self.thumbs
        if t is None or not t.is_absolute() or t == self.mnt or self.mnt in t.parents:
            return self.config_dir / "thumbs"
        return t

    @property
    def thumb_cache_bytes(self) -> int:
        return max(16, self.thumb_cache_mb) << 20


ON = {"1", "on", "true", "yes"}


def env(name: str, default: str | None = None) -> str | None:
    """``DEEDOOP_<name>`` from the environment."""
    return os.environ.get("DEEDOOP_" + name, default)


def _int(value: str | None, default: int) -> int:
    try:
        return int(value) if value else default
    except ValueError:
        return default


DEFAULT_UMASK = 0o000
"""Unraid's convention for shares: folders 777, files 666 (its New Permissions tool)."""


def umask() -> int:
    """``DEEDOOP_UMASK`` (octal, like ``000`` or ``002``) for folders deedoop makes on /mnt.
    Read from the environment each time, so the job process sees it too."""
    raw = (env("UMASK") or "").strip()
    try:
        v = int(raw, 8) if raw else DEFAULT_UMASK
    except ValueError:
        return DEFAULT_UMASK
    return v & 0o777 if 0 <= v <= 0o777 else DEFAULT_UMASK


def folder_mode() -> int:
    """The mode of folders deedoop makes on /mnt (plan destinations, quarantine)."""
    return 0o777 & ~umask()


def load() -> AppConfig:
    config_dir = Path(env("CONFIG", "/config"))
    legacy = env("PASSWORD") or None
    proxies = tuple(p.strip() for p in (env("TRUSTED_PROXIES") or "").split(",") if p.strip())
    return AppConfig(
        config_dir=config_dir,
        mnt=Path(env("MNT", "/mnt")),
        host=env("HOST", ALL_INTERFACES),
        port=int(env("PORT", "8080")),
        admin_password=env("ADMIN_PASSWORD") or legacy,
        legacy_password_set=legacy is not None,
        trusted_proxies=proxies,
        https=(env("HTTPS") or "").strip().lower() in ON,
        tls_cert=Path(env("TLS_CERT") or config_dir / "tls" / "cert.pem"),
        tls_key=Path(env("TLS_KEY") or config_dir / "tls" / "key.pem"),
        thumbs=Path(env("THUMBS")) if env("THUMBS") else None,
        thumb_cache_mb=_int(env("THUMB_CACHE_MB"), 1024),
        tls_names=tuple(n.strip() for n in (env("TLS_NAMES") or "").split(",") if n.strip()),
        index_ram=_ram_folder(env("INDEX_RAM"), config_dir, Path(env("MNT", "/mnt"))),
        index_save_minutes=max(5, _int(env("INDEX_SAVE_MINUTES"), 60)),
    )


def _ram_folder(raw: str | None, config_dir: Path, mnt: Path) -> Path | None:
    """``DEEDOOP_INDEX_RAM``: an absolute folder that is neither appdata nor
    under /mnt (SC2: deedoop writes nothing there outside safepath)."""
    if not raw or not raw.strip():
        return None
    p = Path(raw.strip())
    if not p.is_absolute() or p == config_dir or p == mnt or mnt in p.parents:
        return None
    return p
