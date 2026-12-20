"""Read archives in place: zip, tar (plain, gz, bz2, xz) and 7z.

Nothing is extracted to disk. Each member is streamed through the same
hashes as a loose file (partial, BLAKE3 and, for photos, the image-data
hash), so members join the same duplicate groups and the coverage report
can tell what an archive holds that is not on disk yet. An archive inside
an archive is opened too, one level deep.

Google Takeout specifics live here as well: multi-part downloads
(``takeout-20240301T101010Z-001.zip``, ``-002.zip``, ...) form one set, and
each photo is paired with its JSON sidecar, following the naming rules
Google uses (truncated names, ``.supplemental-metadata``, ``(1)`` counters,
``-edited`` copies).
"""

from __future__ import annotations

import calendar
import datetime as dt
import io
import json
import os
import re
import stat
import tarfile
import zipfile
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field

import blake3

from . import pace
from .hashing import Expected, FileChanged, _drop_cache, _open
from .imaging import IMAGE_HASH_EXTS, MAX_IMAGE_BYTES, NotAnImage, image_hash_for
from .limits import MAX_DEPTH, ArchiveTooLarge, Budget
from .metadata import Media, camera_name, normalise_date
from .names import is_clean, readable
from .scanner import ext_of
from .similar import similar_hashes

TAR_SUFFIXES = (".tar", ".tar.gz", ".tgz", ".tar.bz2", ".tbz2", ".tbz", ".tar.xz", ".txz")
ARCHIVE_EXTS = {"zip", "7z", "tar", "gz", "tgz", "bz2", "tbz2", "tbz", "xz", "txz"}
# A nested archive is opened from memory when it is at most this big; a bigger
# one is hashed as a file. Two disks may each hold one at once (issue #86).
NESTED_LIMIT = 256 * 1024 * 1024
JSON_LIMIT = 4 * 1024 * 1024
CHUNK = 1024 * 1024

TAKEOUT_PART = re.compile(r"^(takeout-[0-9A-Za-z]+)-(\d{3})\.(zip|tgz|tar\.gz)$", re.IGNORECASE)


def archive_kind(name: str) -> str | None:
    n = name.lower()
    if n.endswith(".zip"):
        return "zip"
    if n.endswith(".7z"):
        return "7z"
    if n.endswith(TAR_SUFFIXES):
        return "tar"
    return None


def takeout_part(name: str) -> tuple[str, int] | None:
    m = TAKEOUT_PART.match(name)
    return (m.group(1).lower(), int(m.group(2))) if m else None


# -- streaming hashes ------------------------------------------------------------


class Sink:
    """Collects one member's bytes into the hashes, keeping a copy in memory
    only when it is needed (photos, nested archives, Takeout JSON)."""

    def __init__(self, keep_limit: int = 0):
        self.b3 = blake3.blake3()
        self.n = 0
        self.keep_limit = keep_limit
        self.buf: bytearray | None = bytearray() if keep_limit else None

    def write(self, b: bytes) -> int:
        self.b3.update(b)
        self.n += len(b)
        if self.buf is not None:
            if len(self.buf) + len(b) > self.keep_limit:
                self.buf = None
            else:
                self.buf += b
        return len(b)


@dataclass
class Member:
    path: str  # inside the archive, '/'-separated
    size: int
    mtime_ns: int
    hashes: dict[str, bytes] = field(default_factory=dict)
    media: Media | None = None
    sidecar: dict | None = None  # parsed Takeout JSON
    error: str | None = None
    children: list[Member] = field(default_factory=list)
    nested_kind: str | None = None
    odd_name: bool = False  # the name in the archive was not valid UTF-8; ``path`` is names.readable()
    deferred: bool = False  # listed, not read: no other file has its size (may_defer)

    @classmethod
    def named(cls, raw: str, size: int, mtime_ns: int) -> Member:
        """A member called ``raw`` in the archive. A name that is not valid UTF-8
        is read as Windows-1252 text (names.readable) so one odd name never stops the scan (SC7)."""
        if is_clean(raw):
            return cls(raw, size, mtime_ns)
        return cls(readable(raw), size, mtime_ns, odd_name=True)

    @property
    def dir(self) -> str:
        return self.path.rpartition("/")[0]

    @property
    def name(self) -> str:
        return self.path.rpartition("/")[2]

    def walk(self) -> Iterator[Member]:
        """This member and the members of an archive inside it."""
        yield self
        for c in self.children:
            yield from c.walk()


def _why(e: BaseException, prefix: str = "") -> str:
    """An exception as one storable line (its text may quote an odd member name)."""
    return readable(f"{prefix}{e}" if prefix else f"{type(e).__name__}: {e}")[:300]


def _keep_limit(name: str, size: int, depth: int) -> int:
    ext = ext_of(name)
    if ext in IMAGE_HASH_EXTS and size <= MAX_IMAGE_BYTES:
        return MAX_IMAGE_BYTES
    if depth < MAX_DEPTH and archive_kind(name) and size <= NESTED_LIMIT:
        return NESTED_LIMIT
    if ext == "json" and size <= JSON_LIMIT:
        return JSON_LIMIT
    return 0


def may_defer(name: str, size: int) -> bool:
    """A member that can wait until another file has its size: not a photo (a
    recompressed or re-tagged copy has another size, so photos are always
    read), not Takeout JSON, not an archive to open, not empty."""
    ext = ext_of(name)
    return size > 0 and ext not in IMAGE_HASH_EXTS and ext != "json" and not archive_kind(name)


# Given the sizes of the members that may wait, the ones no file in the index
# has (archive_index.unique_sizes). Read from the zip's table of contents
# before anything is decompressed.
Defer = Callable[[set[int]], set[int]]


def _deferred_zip(infos: list, defer: Defer | None) -> set[int]:
    """Which members of a zip (by place in ``infos``) are listed without being
    read: their size is not shared, inside the zip or in the index. A zip with
    a path twice or an odd name is read whole: a later read finds a member by
    its name."""
    if defer is None:
        return set()
    names: dict[str, int] = {}
    sizes: dict[int, int] = {}
    for info in infos:
        name = info.filename.lstrip("/")
        names[name] = names.get(name, 0) + 1
        sizes[info.file_size] = sizes.get(info.file_size, 0) + 1
    if any(n > 1 for n in names.values()):
        return set()
    maybe = {i for i, info in enumerate(infos)
             if sizes[info.file_size] == 1 and is_clean(info.filename) and may_defer(info.filename, info.file_size)}
    if not maybe:
        return set()
    lone = defer({infos[i].file_size for i in maybe})
    return {i for i in maybe if infos[i].file_size in lone}


def _finish(m: Member, sink: Sink, depth: int, checkpoint, budget: Budget | None = None) -> Member:
    m.size = sink.n
    # Only the full BLAKE3: a member is read whole anyway, and the quick hash
    # (partial) only picks the files on disk worth reading in full. Kept for
    # every member it was 8M rows, stored twice, that nothing read (0.53 GB of
    # A large 12.8 GB index, 2026-12-15).
    m.hashes["blake3"] = sink.b3.digest()
    data = bytes(sink.buf) if sink.buf is not None else None
    sink.buf = None  # one copy in memory, not two, while it is read (issue #86)
    ext = ext_of(m.name)
    if data is not None and ext in IMAGE_HASH_EXTS:
        try:
            m.hashes["img_exact"] = image_hash_for(ext, data)
            m.hashes.update(similar_hashes(data))
        except NotAnImage as e:
            m.hashes["img_none"] = str(e).encode()
        except Exception as e:  # noqa: BLE001 - one odd photo must not lose the whole archive (v0.26.1)
            m.hashes["img_none"] = _why(e).encode()
        m.media = pillow_media(data)
    elif data is not None and ext == "json":
        m.sidecar = parse_sidecar(data)
    elif data is not None and depth < MAX_DEPTH and archive_kind(m.name):
        m.nested_kind = archive_kind(m.name)
        try:
            m.children = list(iter_members(io.BytesIO(data), m.nested_kind, depth=depth + 1, checkpoint=checkpoint,
                                           budget=budget))
        except ArchiveTooLarge:
            raise  # the whole archive is over the limit, not just this inner one
        except Exception as e:  # noqa: BLE001 - a broken inner archive is just a file
            m.error = _why(e, "cannot open inner archive: ")
            m.children = []
    return m


def _pump(src, sink: Sink, checkpoint, budget: Budget | None) -> None:
    while True:
        if checkpoint:
            checkpoint()
        b = src.read(CHUNK)
        if not b:
            break
        if budget:
            budget.read(len(b))
        # No pace.spend here: the disk is paced by what PacedFile reads from it,
        # not by what it decompresses to (a 26 MB zip of compressed blocks
        # charged its unpacked size, and the index paid for it once more).
        sink.write(b)


# -- readers -----------------------------------------------------------------


def _iter_zip(fileobj, depth: int, checkpoint, budget: Budget | None = None, skip: int = 0,
              defer: Defer | None = None) -> Iterator[Member]:
    with zipfile.ZipFile(fileobj) as zf:
        infos = [info for info in zf.infolist() if not info.is_dir()]
        wait = _deferred_zip(infos, defer if depth == 0 else None)
        for n, info in enumerate(infos):
            if n < skip:  # saved by an earlier read: nothing to decompress
                continue
            try:
                ts = calendar.timegm((*info.date_time, 0, 0, 0))
            except (ValueError, OverflowError):
                ts = 0
            if budget:
                budget.member()
            m = Member.named(info.filename.lstrip("/"), info.file_size, ts * 1_000_000_000)
            if n in wait:
                # Its size is its own: it cannot be a copy of anything yet. Listed
                # now, read by the full-hash step once a file of that size turns up
                # (engine._deferred_members). Its size is the table of contents'
                # claim (SC4): a member that waits is never counted as a copy.
                m.deferred = True
                yield m
                continue
            sink = Sink(_keep_limit(m.name, info.file_size, depth))
            try:
                with zf.open(info) as f:
                    _pump(f, sink, checkpoint, budget)
            # ValueError: a local header whose name is not the UTF-8 it claims to be.
            except (RuntimeError, zipfile.BadZipFile, NotImplementedError, OSError, EOFError, ValueError) as e:
                m.error = _why(e)
                yield m
                continue
            yield _finish(m, sink, depth, checkpoint, budget)


def _iter_tar(fileobj, depth: int, checkpoint, budget: Budget | None = None, skip: int = 0) -> Iterator[Member]:
    with tarfile.open(fileobj=fileobj, mode="r|*") as tf:
        n = 0
        for ti in tf:
            if not ti.isfile():
                continue
            n += 1
            if n <= skip:  # saved by an earlier read: streamed past, not hashed
                if checkpoint:
                    checkpoint()
                continue
            if budget:
                budget.member()
            # tarfile decodes names with surrogateescape: Member.named() keeps them storable.
            m = Member.named(_strip_dot_slash(ti.name), ti.size, int(ti.mtime) * 1_000_000_000)
            sink = Sink(_keep_limit(m.name, ti.size, depth))
            f = tf.extractfile(ti)
            if f is None:
                continue
            try:
                _pump(f, sink, checkpoint, budget)
            except (tarfile.TarError, OSError, EOFError) as e:
                m.error = _why(e)
                yield m
                continue
            yield _finish(m, sink, depth, checkpoint, budget)


def _iter_7z(fileobj, depth: int, checkpoint, budget: Budget | None = None, skip: int = 0) -> Iterator[Member]:
    import py7zr
    from py7zr.helpers import get_sanitized_output_path
    from py7zr.io import Py7zIO, WriterFactory

    done: list[Member] = []

    def _ts(info) -> int:
        return int(info.creationtime.timestamp()) * 1_000_000_000 if info is not None and info.creationtime else 0

    with py7zr.SevenZipFile(fileobj, mode="r") as z:
        # py7zr names each writer after its own output path: "_0", "_1" added to
        # a repeated name, and some names cleaned. Work the same keys out here,
        # in archive order, so each member keeps its real name, size and date;
        # a name py7zr refuses is left out of the read (it would fail the whole
        # archive) and recorded as not read (issue #90).
        by_out: dict[str, tuple[str, object]] = {}
        refused: list[tuple[str, object]] = []
        seen_names: dict[str, int] = {}
        for f, info in zip(z.files, z.list(), strict=True):
            if f.filename not in seen_names:
                out, seen_names[f.filename] = f.filename, 0
            else:
                out = f"{f.filename}_{seen_names[f.filename]}"
                seen_names[f.filename] += 1
            if f.is_directory or f.is_socket:
                continue
            if budget:
                budget.member()
            try:
                by_out[get_sanitized_output_path(out, None).as_posix()] = (f.filename, info)
            except Exception:  # noqa: BLE001 - py7zr refuses the name (a path out of the archive, say)
                refused.append((f.filename, info))

        class Writer(Py7zIO):
            def __init__(self, key: str):
                name, info = by_out.get(key, (key, None))
                size = info.uncompressed if info else 0
                self.key = key
                self.member = Member.named(name.lstrip("/"), size, _ts(info))
                self.sink = Sink(_keep_limit(self.member.name, size, depth))
                self.closed = False

            def write(self, s):
                if checkpoint:
                    checkpoint()
                if budget:
                    budget.read(len(s))
                return self.sink.write(bytes(s))  # the disk is paced by PacedFile

            def read(self, size=None):
                return b""

            def seek(self, offset, whence=0):
                return 0

            def flush(self):
                return None

            def size(self):
                return self.sink.n

            def close(self):
                if not self.closed:
                    self.closed = True
                    written.add(self.key)
                    done.append(_finish(self.member, self.sink, depth, checkpoint, budget))

        class Factory(WriterFactory):
            def create(self, filename: str) -> Py7zIO:
                return Writer(filename)

        written: set[str] = set()
        bad = {name for name, _ in refused}
        if bad:
            z.extract(targets=[f.filename for f in z.files if f.filename not in bad], factory=Factory())
        else:
            z.extract(factory=Factory())
    # Members that produced no write (empty files) still exist.
    for key, (name, info) in by_out.items():
        if key not in written:
            m = Member.named(name.lstrip("/"), 0, _ts(info))
            done.append(_finish(m, Sink(), depth, checkpoint, budget))
    for name, info in refused:
        m = Member.named(name.lstrip("/") or "(no name)", info.uncompressed or 0, _ts(info))
        m.error = "not read: the 7z reader refuses this name"
        done.append(m)
    # py7zr decompresses in its own order: the members an earlier read saved are
    # read again (7z is rare in a backup) and only the rest are handed on.
    yield from done[skip:]


def _strip_dot_slash(name: str) -> str:
    """``./a/b`` and ``/a/b`` become ``a/b``; ``.hidden`` stays ``.hidden``."""
    while name.startswith("./"):
        name = name[2:]
    return name.lstrip("/")


def iter_members(fileobj, kind: str, depth: int = 0, checkpoint: Callable | None = None,
                 budget: Budget | None = None, skip: int = 0, defer: Defer | None = None) -> Iterator[Member]:
    """The files inside, in archive order. ``skip`` leaves out the first ones
    (an earlier read saved them): a zip does not decompress them at all, a tar
    streams past them without hashing. ``defer``: a zip's members whose size
    nothing else has are listed without being read (may_defer)."""
    if kind == "zip":
        yield from _iter_zip(fileobj, depth, checkpoint, budget, skip, defer)
    elif kind == "tar":
        yield from _iter_tar(fileobj, depth, checkpoint, budget, skip)
    elif kind == "7z":
        yield from _iter_7z(fileobj, depth, checkpoint, budget, skip)
    else:
        raise ValueError(kind)


class PacedFile(io.RawIOBase):
    """An archive file on /mnt whose reads are paced (pace.spend) by the bytes
    actually read from the disk. Members decompress to more than that, and an
    archive inside an archive is read from memory: neither costs the disk
    anything, so neither is charged (2026-12-20)."""

    def __init__(self, f):
        super().__init__()
        self.f = f

    def read(self, n: int = -1) -> bytes:
        if n is not None and n > 0:
            pace.spend(n)
            return self.f.read(n)
        b = self.f.read() if n is None or n < 0 else self.f.read(n)
        pace.spend(len(b))
        return b

    def readinto(self, buf) -> int:
        pace.spend(len(buf))
        return self.f.readinto(buf)

    def seek(self, *a):
        return self.f.seek(*a)

    def tell(self) -> int:
        return self.f.tell()

    def seekable(self) -> bool:
        return True

    def readable(self) -> bool:
        return True

    def fileno(self) -> int:
        return self.f.fileno()


class _HashingReader:
    """A file read front to back (a tar is streamed) that hashes what passes:
    the archive's own BLAKE3 comes with its contents, no second read."""

    def __init__(self, f):
        self.f, self.pos, self.b3, self.ok = f, 0, blake3.blake3(), True

    def read(self, n: int = -1) -> bytes:
        b = self.f.read(n)
        self.b3.update(b)
        self.pos += len(b)
        return b

    def tell(self) -> int:
        return self.pos

    def seek(self, *a):  # pragma: no cover - stream mode never seeks; if it did, the hash is not trusted
        self.ok = False
        return self.f.seek(*a)

    def rest(self) -> None:
        while self.read(CHUNK):
            pass


def zip_signature(f, size: int) -> bytes:
    """A zip's own fingerprint: BLAKE3 of its size and its central directory
    (every file's name, sizes, CRC-32 and place in the zip). Read from the end
    of the file only, so it costs a few MB even for a 50 GB Takeout zip. Two
    zips with the same size, quick hash and signature hold the same files."""
    with zipfile.ZipFile(f) as zf:
        start = zf.start_dir
    h = blake3.blake3(size.to_bytes(8, "little"))
    f.seek(start)
    while b := f.read(CHUNK):
        h.update(b)
    return h.digest()


def zip_signature_of(path: str, exp: Expected) -> bytes:
    fd = _open(path)
    with os.fdopen(fd, "rb") as f:
        st = os.fstat(f.fileno())
        if st.st_size != exp.size or st.st_mtime_ns != exp.mtime_ns or not stat.S_ISREG(st.st_mode):
            raise FileChanged()
        sig = zip_signature(f, exp.size)
        st = os.fstat(f.fileno())
        if st.st_size != exp.size or st.st_mtime_ns != exp.mtime_ns:
            raise FileChanged()
    return sig


def stream_archive(path: str, exp: Expected, checkpoint: Callable | None = None,
                   on_position: Callable[[int], None] | None = None, skip: int = 0,
                   found: dict | None = None, defer: Defer | None = None) -> Iterator[Member]:
    """Each top-level member of the archive at ``path`` (read-only), as soon as
    it is read, after the first ``skip``. ``on_position(bytes)`` hears how far
    into the file the reading is, for the progress of a big archive. Raises
    FileChanged (at the start or the end) if the file is not the one indexed.
    ``found`` receives the archive's own hashes once it is read to the end: a
    tar's BLAKE3 (it is streamed whole anyway) or a zip's signature."""
    kind = archive_kind(os.path.basename(path))
    if kind is None:
        raise ValueError(f"not an archive: {path}")
    fd = _open(path)
    with os.fdopen(fd, "rb") as f:
        st = os.fstat(f.fileno())
        if st.st_size != exp.size or st.st_mtime_ns != exp.mtime_ns or not stat.S_ISREG(st.st_mode):
            raise FileChanged()
        pace.spend(0, files=1)  # opening it costs a seek: the busy target counts it
        paced = PacedFile(f)
        src = _HashingReader(paced) if kind == "tar" else paced
        step = checkpoint
        if on_position is not None:
            def step() -> None:  # called between chunks: say where in the file we are
                if checkpoint:
                    checkpoint()
                on_position(src.tell())
        yield from iter_members(src, kind, 0, step, Budget(st.st_size), skip, defer)
        if found is not None:
            if isinstance(src, _HashingReader):
                src.rest()  # the padding after the last file
                if src.ok and src.pos == exp.size:
                    found["blake3"] = src.b3.digest()
            elif kind == "zip":
                found["zip_sig"] = zip_signature(paced, exp.size)
        st = os.fstat(f.fileno())
        if st.st_size != exp.size or st.st_mtime_ns != exp.mtime_ns:
            raise FileChanged()
        _drop_cache(f.fileno())  # a 50 GB Takeout would push every other container's files out of RAM


def read_archive(path: str, exp: Expected, checkpoint: Callable | None = None,
                 on_position: Callable[[int], None] | None = None) -> list[Member]:
    """Every member of the archive at ``path`` at once (see stream_archive)."""
    return list(stream_archive(path, exp, checkpoint, on_position))


def hash_members(path: str, exp: Expected, wanted: dict[str, int], checkpoint: Callable | None = None,
                 on_bytes: Callable[[int], None] | None = None) -> dict[str, bytes | str]:
    """The BLAKE3 of some top-level members of a zip, by path: those listed
    without being read (Member.deferred) once a file of their size turned up.
    Each value is the digest, or why it could not be read. Only these members
    are decompressed, within the archive's budget (SC4); the zip is paced by
    what is read from disk (PacedFile). Raises FileChanged if the zip is not
    the one indexed."""
    if archive_kind(os.path.basename(path)) != "zip":
        raise ValueError(f"not a zip: {path}")
    out: dict[str, bytes | str] = {}
    fd = _open(path)
    with os.fdopen(fd, "rb") as f:
        st = os.fstat(f.fileno())
        if st.st_size != exp.size or st.st_mtime_ns != exp.mtime_ns or not stat.S_ISREG(st.st_mode):
            raise FileChanged()
        pace.spend(0, files=1)
        budget = Budget(st.st_size)
        with zipfile.ZipFile(PacedFile(f)) as zf:
            for info in zf.infolist():
                name = info.filename.lstrip("/")
                if info.is_dir() or name not in wanted or name in out:
                    continue
                budget.member()
                sink = Sink(0)
                try:
                    with zf.open(info) as fp:
                        _pump(fp, sink, checkpoint, budget)
                except (RuntimeError, zipfile.BadZipFile, NotImplementedError, OSError, EOFError, ValueError) as e:
                    out[name] = _why(e)
                    continue
                if sink.n != wanted[name]:
                    out[name] = f"holds {sink.n:,} bytes, not the {wanted[name]:,} its table of contents says"
                    continue
                out[name] = sink.b3.digest()
                if on_bytes:
                    on_bytes(sink.n)
        st = os.fstat(f.fileno())
        if st.st_size != exp.size or st.st_mtime_ns != exp.mtime_ns:
            raise FileChanged()
        _drop_cache(f.fileno())
    for name in wanted.keys() - out.keys():
        out[name] = "no longer inside the archive"
    return out


def zip_repeated_names(path: str) -> int:
    """How many files in a zip share a path with an earlier one, from its
    central directory alone (quick even for a 50 GB zip: nothing is
    decompressed). The index holds one row per path, so these were never
    compared (issue #65)."""
    if archive_kind(os.path.basename(path)) != "zip":
        raise ValueError(f"not a zip: {path}")
    fd = _open(path)
    seen: set[str] = set()
    repeated = 0
    with os.fdopen(fd, "rb") as f, zipfile.ZipFile(f) as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            name = readable(info.filename.lstrip("/"))
            if name in seen:
                repeated += 1
            seen.add(name)
    return repeated


def read_member_bytes(path: str, member: str, limit: int = MAX_IMAGE_BYTES) -> bytes:
    """Bytes of one zip member, for thumbnails. Other formats would need a
    full sequential read, so they are not supported here."""
    if archive_kind(os.path.basename(path)) != "zip":
        raise NotAnImage("previews are only available for zip members")
    fd = _open(path)
    with os.fdopen(fd, "rb") as f, zipfile.ZipFile(f) as zf:
        info = zf.getinfo(member)
        if info.file_size > limit:
            raise NotAnImage("too large to preview")
        with zf.open(info) as fp:
            data = fp.read(limit + 1)
        if len(data) > limit:
            raise NotAnImage("too large to preview")
        return data


# -- photo metadata from memory -------------------------------------------------


def _ratio(v) -> float:
    try:
        return float(v)
    except (TypeError, ValueError, ZeroDivisionError):
        return 0.0


def _gps(coord, ref) -> float | None:
    try:
        d, m, s = (_ratio(x) for x in coord)
    except (TypeError, ValueError):
        return None
    v = d + m / 60 + s / 3600
    return -v if str(ref).upper() in ("S", "W") else v


def pillow_media(data: bytes) -> Media | None:
    """Basic metadata for a photo held in memory (ExifTool needs a file)."""
    try:
        from PIL import Image

        with Image.open(io.BytesIO(data)) as im:
            exif = im.getexif()
            sub = exif.get_ifd(0x8769)
            gps = exif.get_ifd(0x8825)
            m = Media(mime=Image.MIME.get(im.format or "", None), width=im.size[0], height=im.size[1])
            m.taken_at = normalise_date(sub.get(36867) or sub.get(36868) or exif.get(306))
            m.camera = camera_name(exif.get(271), exif.get(272))
            m.orientation = exif.get(274)
            if gps.get(2) and gps.get(4):
                lat, lon = _gps(gps[2], gps.get(1)), _gps(gps[4], gps.get(3))
                if lat is not None and lon is not None and (lat or lon):
                    m.gps_lat, m.gps_lon = lat, lon
            return m
    except Exception:  # noqa: BLE001 - metadata is best effort
        return None


# -- Google Takeout sidecars ----------------------------------------------------


def parse_sidecar(data: bytes) -> dict | None:
    """The useful part of a Google Photos JSON sidecar, or None for other JSON."""
    try:
        d = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(d, dict) or "title" not in d or not ("photoTakenTime" in d or "creationTime" in d):
        return None
    taken = None
    ts = (d.get("photoTakenTime") or d.get("creationTime") or {}).get("timestamp")
    try:
        if ts:
            taken = dt.datetime.fromtimestamp(int(ts), dt.UTC).strftime("%Y-%m-%d %H:%M:%S")
    except (ValueError, OverflowError, OSError):
        taken = None
    geo = d.get("geoData") or d.get("geoDataExif") or {}
    lat, lon = geo.get("latitude"), geo.get("longitude")
    if not isinstance(lat, (int, float)) or not isinstance(lon, (int, float)) or (lat == 0 and lon == 0):
        lat = lon = None
    # JSON may spell a lone surrogate ("\\ud800"), which SQLite cannot store (SC7).
    return {"title": readable(str(d.get("title") or "")), "taken_at": taken, "lat": lat, "lon": lon,
            "description": readable(str(d.get("description") or "")[:1000]) or None}


_SUPPLEMENTAL = "supplemental-metadata"
_COUNTER = re.compile(r"^(?P<base>.*?)(?P<n>\(\d+\))$")
_EDITED = re.compile(r"-(edited|bearbeitet|modifié|editado|modificato|bewerkt|編集済み)$", re.IGNORECASE)


def sidecar_base(json_name: str) -> tuple[str, str]:
    """``IMG_1.JPG.supplemental-metadata(1).json`` -> (``IMG_1.JPG``, ``(1)``).

    Google truncates ``.supplemental-metadata`` to fit a 51-character name,
    so any non-empty prefix of it is removed too."""
    base = json_name[:-5] if json_name.lower().endswith(".json") else json_name
    counter = ""
    m = _COUNTER.match(base)
    if m:
        base, counter = m.group("base"), m.group("n")
    head, dot, last = base.rpartition(".")
    if dot and head and last and _SUPPLEMENTAL.startswith(last.lower()) and "." in head:
        base = head
    return base, counter


def match_sidecars(names: dict[str, int], jsons: dict[str, tuple[int, dict]]) -> dict[int, int]:
    """Pair photos with sidecars inside one folder.

    ``names`` maps media file names to file ids; ``jsons`` maps JSON names to
    (file id, parsed sidecar). Returns {media file id: json file id}.
    """
    out: dict[int, int] = {}
    lower = {n.lower(): n for n in names}

    def find(candidate: str) -> str | None:
        return candidate if candidate in names else lower.get(candidate.lower())

    for jname, (jid, side) in jsons.items():
        base, counter = sidecar_base(jname)
        targets: list[str] = []
        title = side.get("title") or ""
        for cand in (base, title):
            if not cand:
                continue
            stem, dot, ext = cand.rpartition(".")
            if counter and dot:
                targets.append(f"{stem}{counter}.{ext}")
            targets.append(cand)
        hit = None
        for t in targets:
            hit = find(t)
            if hit:
                break
        if hit is None and len(base) >= 30:
            # Long names: Google cut the media name too; match on the prefix.
            pref = [n for n in names if n.startswith(base) or n.lower().startswith(base.lower())]
            if len(pref) == 1:
                hit = pref[0]
        if hit is None:
            continue
        out.setdefault(names[hit], jid)
        # The "-edited" copy shares the original's sidecar.
        stem, dot, ext = hit.rpartition(".")
        for n, fid in names.items():
            s2, d2, e2 = n.rpartition(".")
            if fid not in out and d2 and e2.lower() == ext.lower() and _EDITED.sub("", s2) == stem and s2 != stem:
                out[fid] = jid
    return out
