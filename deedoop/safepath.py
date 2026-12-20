"""The only place that renames, links or deletes files on /mnt (rule SC2).

Paths come from the index, so they were real folders when the scan saw them
(scans never follow symbolic links). Between the scan and a change, someone
who can write to a share could swap a folder for a symlink that points
elsewhere (audit finding A9). Every function here therefore opens each folder
of the path from ``/`` down with ``O_NOFOLLOW`` and acts through that folder's
file descriptor: a symlink anywhere in the path makes the call fail instead
of being followed, and the check cannot go stale before the action.

All functions take absolute, normalised paths and raise :class:`UnsafePath`
for anything else.
"""

from __future__ import annotations

import ctypes
import ctypes.util
import errno
import os
import stat
from contextlib import contextmanager

_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | _CLOEXEC


class UnsafePath(OSError):
    """The path is not absolute and normalised, or goes through a symbolic link."""


class Exists(FileExistsError):
    """Something is already at the destination; nothing was overwritten."""


def check(path: str) -> list[str]:
    """Split an absolute, normalised path into its parts."""
    if not path.startswith("/") or "\0" in path:
        raise UnsafePath(f"not an absolute path: {path!r}")
    parts = path.split("/")[1:]
    if not parts or any(p in ("", ".", "..") for p in parts):
        raise UnsafePath(f"not a normalised path: {path!r}")
    return parts


def inside(path: str, base: str) -> bool:
    """``path`` is ``base`` or below it, comparing the real locations."""
    real = os.path.realpath(path)
    root = os.path.realpath(base).rstrip("/")
    return real == root or real.startswith(root + "/")


@contextmanager
def parent(path: str):
    """Yield ``(dir_fd, name)`` for the folder holding ``path``, opened without
    following any symbolic link on the way."""
    parts = check(path)
    fd = os.open("/", _DIR_FLAGS)
    try:
        for comp in parts[:-1]:
            try:
                nfd = os.open(comp, _DIR_FLAGS, dir_fd=fd)
            except OSError as e:
                if e.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise UnsafePath(f"a folder in the path is a symbolic link or not a folder: {path}") from None
                raise
            os.close(fd)
            fd = nfd
        yield fd, parts[-1]
    finally:
        os.close(fd)


def rename_noclobber(src: str, dst: str) -> None:
    """Move ``src`` to ``dst`` without ever overwriting ``dst``."""
    with parent(src) as (sfd, sname), parent(dst) as (dfd, dname):
        try:
            _rename_noreplace(sfd, sname, dfd, dname, dst)
            return
        except FileExistsError:
            raise
        except OSError as e:
            if e.errno not in _FALLBACK_ERRNOS:
                raise
        # Older kernels or filesystems without RENAME_NOREPLACE: link() fails
        # if dst exists, so it never overwrites; then unlink src (issue #72).
        try:
            os.stat(dname, dir_fd=dfd, follow_symlinks=False)
            raise Exists(dst)
        except FileNotFoundError:
            pass
        try:
            os.link(sname, dname, src_dir_fd=sfd, dst_dir_fd=dfd, follow_symlinks=False)
        except FileExistsError:
            raise Exists(dst) from None
        os.unlink(sname, dir_fd=sfd)


_RENAME_NOREPLACE = 1
_FALLBACK_ERRNOS = frozenset((errno.ENOSYS, errno.EINVAL, getattr(errno, "EOPNOTSUPP", errno.ENOTSUP)))
_renameat2 = None


def _libc_renameat2():
    global _renameat2
    if _renameat2 is None:
        try:
            fn = ctypes.CDLL(ctypes.util.find_library("c") or None, use_errno=True).renameat2
            fn.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
            fn.restype = ctypes.c_int
            _renameat2 = fn
        except (OSError, AttributeError, TypeError):
            _renameat2 = False  # an older C library: no such call
    return _renameat2


def _rename_noreplace(sfd: int, sname: str, dfd: int, dname: str, dst: str) -> None:
    fn = _libc_renameat2()
    if not fn:
        raise OSError(errno.ENOSYS, "this system cannot move a file without the risk of overwriting another")
    if fn(sfd, os.fsencode(sname), dfd, os.fsencode(dname), _RENAME_NOREPLACE) != 0:
        e = ctypes.get_errno()
        if e == errno.EEXIST:
            raise Exists(dst)
        if e in _FALLBACK_ERRNOS:
            raise OSError(e, "this filesystem cannot move a file without the risk of overwriting another")
        raise OSError(e, os.strerror(e))


def link(target: str, new: str) -> None:
    """Make ``new`` a hardlink to ``target``."""
    with parent(target) as (tfd, tname), parent(new) as (nfd, nname):
        os.link(tname, nname, src_dir_fd=tfd, dst_dir_fd=nfd, follow_symlinks=False)


def unlink(path: str, missing_ok: bool = False) -> None:
    with parent(path) as (fd, name):
        try:
            os.unlink(name, dir_fd=fd)
        except FileNotFoundError:
            if not missing_ok:
                raise


def mkdir(path: str, mode: int | None = None) -> None:
    """Make a folder. ``mode`` is set exactly, whatever the process umask, so
    folders deedoop makes on a share follow the UMASK setting (Unraid's 777 by
    default) and other users of the share can keep using them."""
    with parent(path) as (fd, name):
        os.mkdir(name, 0o777 if mode is None else mode, dir_fd=fd)
        if mode is not None:
            dfd = os.open(name, _DIR_FLAGS, dir_fd=fd)
            try:
                os.fchmod(dfd, mode)
            finally:
                os.close(dfd)


def rmdir(path: str) -> None:
    with parent(path) as (fd, name):
        os.rmdir(name, dir_fd=fd)


def open_read(path: str):
    """Open an existing regular file for reading without following any symlink."""
    with parent(path) as (dfd, name):
        try:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | _CLOEXEC, dir_fd=dfd)
        except OSError as e:
            if e.errno in (errno.ELOOP, errno.ENOTDIR):
                raise UnsafePath(f"not a regular file or is a symbolic link: {path}") from None
            raise
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise UnsafePath(f"not a regular file: {path}")
        return os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise


def open_new(path: str, mode: int = 0o600):
    """Open a new file for writing; fails if anything is already there.

    Owner-only until the caller sets the final mode (the cross-disk copy in
    changes.py copies the original's mode with ``shutil.copystat``), so a
    half-written copy is never readable by others."""
    with parent(path) as (fd, name):
        nfd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | _CLOEXEC,
                      mode, dir_fd=fd)
    return os.fdopen(nfd, "wb")
