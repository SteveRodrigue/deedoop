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
    unraid_url: str = ""
    """Unraid's web UI (``DEEDOOP_UNRAID_URL``, such as ``https://tower.local:4443``) for the
    Files link to Unraid's file manager; empty: the server deedoop is opened on, plain http."""

    thumbs: Path | None = None
    """Thumbnail and poster cache (``DEEDOOP_THUMBS``); default ``/config/thumbs``.
    Not in ``/tmp``: that is RAM on Unraid (Safe first, CLAUDE.md)."""
    thumb_cache_mb: int = 1024
    """The cache's size limit (``DEEDOOP_THUMB_CACHE_MB``); the oldest go first beyond it."""

    @property
    def db_path(self) -> Path:
        return self.config_dir / "deedoop.db"

    @property
    def thumbs_dir(self) -> Path:
        # SC2: deedoop writes nothing on /mnt outside safepath, so a cache path
        # there (or a relative one) is ignored and the default is used.
        t = self.thumbs
        if t is None or not t.is_absolute():
            return self.config_dir / "thumbs"
        norm = Path(os.path.normpath(t))
        mnt = Path(os.path.normpath(self.mnt))
        if norm == mnt or mnt in norm.parents:
            return self.config_dir / "thumbs"
        return norm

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
        unraid_url=_web_url(env("UNRAID_URL") or ""),
    )


def _web_url(value: str) -> str:
    """An http(s) address with no path, query or user name (SC7), else empty."""
    from urllib.parse import urlsplit

    value = value.strip().rstrip("/")
    try:
        u = urlsplit(value)
        u.port  # noqa: B018 - raises on a bad port
    except ValueError:
        return ""
    if u.scheme not in ("http", "https") or not u.hostname or u.username or u.password or u.path \
            or u.query or u.fragment:
        return ""
    return value
