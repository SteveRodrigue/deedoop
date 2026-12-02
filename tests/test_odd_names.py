"""File names that are not valid UTF-8 never fail a scan (SC7, deedoop/names.py).

Scan #9 on a real array failed with "UnicodeEncodeError: 'utf-8' codec can't
encode characters ...: surrogates not allowed" while reading archives: a tar
member named in an old code page reached SQLite. These tests use names in
Latin-1 and CP850, the way old Windows backups store them."""

import io
import os
import tarfile
import zipfile

import pytest

from deedoop import db
from deedoop.archive_index import store_archive
from deedoop.archives import Member, parse_sidecar
from deedoop.control import Control, Status
from deedoop.engine import ScanContext, run_scan
from deedoop.names import escaped, is_clean, readable
from tests.conftest import write

LATIN1 = b"caf\xe9 cr\xe8me.txt"  # "café crème.txt" in Latin-1: not UTF-8
SHOWN = "caf\\xe9 cr\\xe8me.txt"  # in a log line about a file on disk
NAME = "café crème.txt"  # an archive member's stored name


def scan_logged(cfg) -> tuple[dict, list[str]]:
    c = db.connect(cfg.db_path)
    try:
        jid = db.enqueue_job(c, "scan")
    finally:
        c.close()
    st = Status()
    out = run_scan(ScanContext(cfg.db_path, cfg.mnt, jid, Control(), st))
    return out, [m for _, level, m in st.recent_log(200) if level == "warn"]


def raw_tar(entries: dict[bytes, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.GNU_FORMAT,
                      encoding="utf-8", errors="surrogateescape") as t:
        for name, data in entries.items():
            ti = tarfile.TarInfo(os.fsdecode(name))  # the raw bytes go into the header
            ti.size, ti.mtime = len(data), 1_600_000_000
            t.addfile(ti, io.BytesIO(data))
    return buf.getvalue()


def member_names(conn) -> set[str]:
    return {r[0] for r in conn.execute("SELECT name FROM files WHERE container_id != 0")}


# -- unit -------------------------------------------------------------------------


def test_readable_names():
    odd = os.fsdecode(LATIN1)
    assert not is_clean(odd) and readable(odd) == NAME and escaped(odd) == SHOWN
    assert readable(os.fsdecode(b"\x92s \x81")) == "\u2019s \x81"  # Windows-1252, Latin-1 where it has no meaning
    assert readable("café.txt") == "café.txt" and is_clean("café.txt")
    assert readable("a\ud800b") == "a\\ud800b"  # a lone surrogate from a JSON escape
    assert is_clean(readable(odd + "\udfff")) and is_clean(escaped(odd + "\udfff"))


def test_member_named_keeps_odd_names_readable():
    m = Member.named("dir/" + os.fsdecode(LATIN1), 3, 0)
    assert m.odd_name and m.path == "dir/" + NAME and m.name == NAME
    assert not Member.named("dir/café.txt", 3, 0).odd_name


def test_sidecar_with_a_lone_surrogate_is_storable():
    side = parse_sidecar(b'{"title": "IMG\\ud800.jpg", "photoTakenTime": {"timestamp": "1"},'
                         b' "description": "x\\udce9"}')
    assert side["title"] == "IMG\\ud800.jpg" and side["description"] == "xé"


# -- scans ------------------------------------------------------------------------


def test_tar_member_with_a_latin1_name_is_indexed(unraid, conn):
    """The crash from scan #9: the scan finishes, the member is kept under a
    readable name, still matches its loose copy, and the log says so."""
    m = unraid.mnt
    data = os.urandom(50_000)
    write(m / "disk1/Photos/original.txt", data)
    write(m / "disk2/Photos/old.tar", raw_tar({b"Docs/" + LATIN1: data, b"Docs/ok.txt": b"fine"}))
    db.set_settings(conn, {"shares": ["Photos"], "archives_everywhere": True})
    out, warns = scan_logged(unraid)
    assert out["archives"] == 1
    assert {NAME, "ok.txt"} <= member_names(conn)
    assert conn.execute("SELECT cov_exact FROM archives").fetchone()[0] == 1
    assert any("old.tar" in w and "not valid UTF-8" in w and NAME in w for w in warns)


def test_nested_zip_in_tar_with_odd_names(unraid, conn):
    inner = raw_tar({b"\x82t\x82.txt": b"summer"})  # "été" in CP850
    write(unraid.mnt / "disk2/Photos/outer.tar", raw_tar({b"inner.tar": inner, LATIN1: b"x"}))
    db.set_settings(conn, {"shares": ["Photos"], "archives_everywhere": True})
    scan_logged(unraid)
    assert {NAME, "‚t‚.txt", "inner.tar"} <= member_names(conn)


def _bad_utf8_zip(both: bool) -> bytes:
    """A zip that flags its names as UTF-8 but holds Latin-1 bytes: in the local
    header only (``both=False``), or in the central directory too."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("café.txt", b"one")  # non-ASCII: zipfile sets the UTF-8 flag
        z.writestr("ok.txt", b"two")
    data = buf.getvalue()
    good, bad = "café.txt".encode(), b"caf\xe9\xff.txt"
    assert len(good) == len(bad) and data.count(good) == 2
    return data.replace(good, bad) if both else data.replace(good, bad, 1)


def test_zip_member_with_a_bad_local_name_is_skipped_alone(unraid, conn):
    write(unraid.mnt / "disk2/Photos/local.zip", _bad_utf8_zip(both=False))
    db.set_settings(conn, {"shares": ["Photos"], "archives_everywhere": True})
    scan_logged(unraid)
    rows = {r[0]: r[1] for r in conn.execute("SELECT name, error FROM files WHERE container_id != 0")}
    assert rows["ok.txt"] is None
    assert rows["café.txt"] and "UnicodeDecodeError" in rows["café.txt"]


def test_zip_with_bad_names_everywhere_is_one_unreadable_archive(unraid, conn):
    write(unraid.mnt / "disk2/Photos/central.zip", _bad_utf8_zip(both=True))
    write(unraid.mnt / "disk2/Photos/fine.zip", b"")
    db.set_settings(conn, {"shares": ["Photos"], "archives_everywhere": True})
    out, warns = scan_logged(unraid)
    err = conn.execute("SELECT a.error FROM archives a JOIN files f ON f.id = a.file_id "
                       "WHERE f.name = 'central.zip'").fetchone()[0]
    assert err and "UnicodeDecodeError" in err and is_clean(err)
    assert any("central.zip" in w for w in warns)


def test_7z_member_with_an_odd_name(unraid, conn, tmp_path, monkeypatch):
    """py7zr reads names as UTF-16; a name it hands over with surrogates (as
    tar does) is kept readable like any other."""
    py7zr = pytest.importorskip("py7zr")
    from py7zr import archiveinfo

    src = tmp_path / "src"
    src.mkdir()
    (src / "QQ.txt").write_bytes(b"seven")
    (src / "ok.txt").write_bytes(b"fine")
    write(unraid.mnt / "disk2/Photos/pack.7z", b"")
    with py7zr.SevenZipFile(unraid.mnt / "disk2/Photos/pack.7z", "w") as z:
        z.writeall(src, arcname="")
    real = archiveinfo.read_utf16
    monkeypatch.setattr(archiveinfo, "read_utf16",
                        lambda f: real(f).replace("QQ", os.fsdecode(b"caf\xe9")))
    db.set_settings(conn, {"shares": ["Photos"], "archives_everywhere": True})
    out, warns = scan_logged(unraid)
    assert {"café.txt", "ok.txt"} <= member_names(conn)
    assert any("pack.7z" in w and "not valid UTF-8" in w for w in warns)


def test_a_member_that_cannot_be_stored_is_left_out_alone(unraid, conn):
    """The safety net: whatever text slips through, only that member is lost."""
    write(unraid.mnt / "disk2/Photos/a.zip", b"PK")
    db.set_settings(conn, {"shares": ["Photos"]})
    scan_logged(unraid)
    row = conn.execute("SELECT f.*, r.disk FROM files f JOIN roots r ON r.id = f.root_id "
                       "WHERE f.name = 'a.zip'").fetchone()
    ok = Member("ok.txt", 1, 0, hashes={"blake3": b"1" * 32})
    bad = Member("bad.txt", 1, 0, hashes={"blake3": b"2" * 32}, sidecar={
        "title": "x\udce9", "taken_at": None, "lat": None, "lon": None, "description": None})
    skipped = store_archive(conn, row, [ok, bad], 1, None)
    assert skipped == ["bad.txt: it cannot be saved in the index"]
    assert member_names(conn) == {"ok.txt"}
    assert conn.execute("SELECT COUNT(*) FROM hashes h JOIN files f ON f.id = h.file_id "
                        "WHERE f.container_id != 0").fetchone()[0] == 1  # bad.txt's rows rolled back


def test_files_and_folders_with_odd_names_on_disk_are_skipped(unraid, conn):
    """On disk a readable name would not lead back to the file, so it is left
    out with a warning; the rest of the folder is scanned."""
    m = unraid.mnt
    data = os.urandom(30_000)
    write(m / "disk1/Photos/a.bin", data)
    write(m / "disk2/Photos/b.bin", data)
    base = os.fsencode(m / "disk2/Photos")
    with open(base + b"/" + LATIN1, "wb") as f:
        f.write(data)
    os.mkdir(base + b"/Vieux dossier \xe9t\xe9")
    with open(base + b"/Vieux dossier \xe9t\xe9/c.bin", "wb") as f:
        f.write(data)
    db.set_settings(conn, {"shares": ["Photos"]})
    out, warns = scan_logged(unraid)
    names = {r[0] for r in conn.execute("SELECT name FROM files WHERE container_id = 0")}
    assert names == {"a.bin", "b.bin"}
    assert out["groups"] == 1
    assert any(SHOWN in w and "skipped" in w for w in warns)
    assert any("Vieux dossier \\xe9t\\xe9" in w for w in warns)


def test_odd_names_under_mnt_are_not_offered_as_disks(unraid):
    from deedoop.discovery import list_disks

    os.mkdir(os.fsencode(unraid.mnt / "disks") + b"/usb\xe9")
    assert all(is_clean(d.name) for d in list_disks(unraid.mnt))
