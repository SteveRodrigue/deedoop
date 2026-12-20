"""Duplicati backups read through their own catalogs (backups.py, 2026-12-20).

Read as plain zips, a user's 83,500 Duplicati volumes would have taken about
205 hours: every 100 KB block became index rows of its own, and a block never
matches a file anyway. Now a dblock's table of contents and each dlist's file
list are read, nothing is skipped, and no row is written per block."""

import base64
import hashlib
import io
import json
import os
import time
import zipfile

import pytest

from deedoop import backups, db, pace
from deedoop.archives import PacedFile
from deedoop.hashing import Expected
from deedoop.limits import Budget
from tests.conftest import scan, write

BLOCK = 1024
WHEN = 1_600_000_000  # files' modification time, whole seconds


def _b64(digest: bytes, urlsafe: bool = False) -> str:
    return (base64.urlsafe_b64encode if urlsafe else base64.b64encode)(digest).decode()


def _manifest() -> bytes:
    return json.dumps({"Version": 2, "Blocksize": BLOCK, "BlockHash": "SHA256", "FileHash": "SHA256"}).encode()


def duplicati_set(folder, files: dict[str, bytes], stamps=("20240101T000000Z",), name_prefix="duplicati",
                  per_volume: int = 3) -> list:
    """A Duplicati backup of ``files`` (source path -> bytes) in ``folder``:
    dblocks of BLOCK-sized blocks named by their SHA-256, a dindex and one
    dlist per stamp. Returns the dblock paths."""
    blocks: dict[str, bytes] = {}
    entries = []
    for path, data in files.items():
        for i in range(0, max(len(data), 1), BLOCK):
            b = data[i:i + BLOCK]
            blocks[_b64(hashlib.sha256(b).digest(), urlsafe=True)] = b
        entries.append({"type": "File", "path": path, "hash": _b64(hashlib.sha256(data).digest()),
                        "size": len(data), "time": time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(WHEN)),
                        "metahash": "x", "metasize": 1})
    entries.insert(0, {"type": "Folder", "path": "/source/"})
    names = sorted(blocks)
    out = []
    for n, i in enumerate(range(0, len(names), per_volume)):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("manifest", _manifest())
            for k in names[i:i + per_volume]:
                z.writestr(k, blocks[k])
        out.append(write(folder / f"{name_prefix}-b{n:032x}.dblock.zip", buf.getvalue()))
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("manifest", _manifest())
        z.writestr("vol/x", b"{}")
    write(folder / f"{name_prefix}-i{0:032x}.dindex.zip", buf.getvalue())
    for stamp in stamps:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("manifest", _manifest())
            z.writestr("filelist.json", json.dumps(entries))
        write(folder / f"{name_prefix}-{stamp}.dlist.zip", buf.getvalue())
    return out


@pytest.fixture
def backed_up(unraid, conn):
    """A Duplicati set on disk2 that backed up three files; one of them is on
    disk1 under its own name and date, another under another name (twice, so
    the full-hash phase reads it)."""
    m = unraid.mnt
    photo, report, notes = os.urandom(3000), os.urandom(5000), os.urandom(2500)
    write(m / "disk1/Photos/IMG_1.JPG", photo, mtime=WHEN)
    write(m / "disk1/Photos/renamed.bin", report, mtime=WHEN + 50)
    write(m / "disk1/Photos/renamed-again.bin", report, mtime=WHEN + 99)
    duplicati_set(m / "disk2/Backups/dup", {"/source/Photos/IMG_1.JPG": photo, "/source/Docs/report.pdf": report,
                                            "/source/Docs/notes.txt": notes})
    (m / "user/Backups").mkdir(exist_ok=True)
    db.set_settings(conn, {"shares": ["Photos", "Docs", "Backups"], "archives_everywhere": True})
    return m


def test_volume_names():
    assert backups.volume_kind("duplicati-b0123abcd.dblock.zip") == ("dblock", "duplicati", None)
    assert backups.volume_kind("duplicati-i99.dindex.zip")[0] == "dindex"
    assert backups.volume_kind("nas-20240301T101010Z.dlist.zip") == ("dlist", "nas", "20240301T101010Z")
    assert backups.volume_kind("duplicati-b0123.dblock.zip.aes") is None  # encrypted: a plain file
    assert backups.volume_kind("holiday.zip") is None


def test_the_catalog_is_parsed_a_buffer_at_a_time(monkeypatch):
    """Entries split across reads, whitespace and commas between them: the
    parser never holds more than one buffer and one entry."""
    monkeypatch.setattr(backups, "BUFFER", 7)
    data = json.dumps([{"type": "Folder", "path": "/a/"}, {"type": "File", "path": "/a/b", "size": 3}],
                      indent=2).encode()
    got = list(backups._entries(io.BytesIO(data), Budget(10**6), None))
    assert [e["path"] for e in got] == ["/a/", "/a/b"]


def test_an_entry_too_large_is_refused(monkeypatch):
    monkeypatch.setattr(backups, "MAX_ENTRY", 100)
    data = json.dumps([{"type": "File", "path": "x" * 500}]).encode()
    with pytest.raises(backups.ArchiveTooLarge):
        list(backups._entries(io.BytesIO(data), Budget(10**6), None))


def test_a_backup_set_is_read_through_its_catalog(unraid, conn, backed_up):
    scan(unraid)
    # no row per block: the volumes are noted, not opened member by member
    assert conn.execute("SELECT COUNT(*) FROM archives").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM files WHERE container_id != 0").fetchone()[0] == 0
    kinds = sorted(r[0] for r in conn.execute("SELECT kind FROM backup_volumes"))
    assert kinds.count("dlist") == 1 and kinds.count("dindex") == 1 and kinds.count("dblock") >= 3
    s = conn.execute("SELECT * FROM backup_sets").fetchone()
    assert s["folder"].endswith("/Backups/dup") and s["prefix"] == "duplicati"
    assert s["versions"] == 1 and s["file_hash"] == "SHA256" and s["block_size"] == BLOCK
    assert s["blocks"] == len(backups.unpack(s["sample"]))  # small set: the sample is every block
    # the hints, saved by the scan for the page
    assert s["files"] == 3 and s["twice"] == 0 and s["other_sets"] == 0
    assert s["on_disk"] == 1        # IMG_1.JPG: same name, size and date on disk1
    assert s["confirmed"] == 1      # report.pdf: renamed on disk, read in full anyway, same SHA-256
    sha = conn.execute("SELECT COUNT(*) FROM hashes WHERE kind = 'sha256'").fetchone()[0]
    assert sha == 2                 # the two renamed copies; no SHA-256 row for files no catalog lists


def test_a_second_scan_reads_nothing_again(unraid, conn, backed_up, monkeypatch):
    scan(unraid)
    calls = []
    monkeypatch.setattr(backups, "read_contents", lambda *a: calls.append(a))
    monkeypatch.setattr(backups, "read_catalog", lambda *a: calls.append(a))
    scan(unraid)
    assert calls == []


def test_two_sets_that_share_data_and_a_copied_folder(unraid, conn):
    m = unraid.mnt
    common = {f"/src/{i}.bin": os.urandom(4000) for i in range(6)}
    duplicati_set(m / "disk1/Backups/a", {**common, "/src/only-a.bin": os.urandom(8000)})
    duplicati_set(m / "disk2/Backups/b", common)
    duplicati_set(m / "disk2/Backups/a-copy", {**common, "/src/only-a.bin": b""})  # filled below
    # a-copy: the very same volumes as a
    for p in (m / "disk2/Backups/a-copy").iterdir():
        p.unlink()
    for p in (m / "disk1/Backups/a").iterdir():
        write(m / "disk2/Backups/a-copy" / p.name, p.read_bytes())
    (m / "user/Backups").mkdir(exist_ok=True)
    db.set_settings(conn, {"shares": ["Backups"], "archives_everywhere": True})
    scan(unraid)
    sets = {s["folder"].rsplit("/", 1)[1]: s for s in backups.set_list(conn)}
    a = sets["a"]
    by = {x["folder"].rsplit("/", 1)[1]: x for x in a["shares"]}
    assert by["a-copy"]["same"] and by["a-copy"]["pct"] == 100
    assert not by["b"]["same"] and 0 < by["b"]["pct"] < 100
    assert a["other_sets"] == 7  # every file of a is also kept by a-copy (and 6 by b)
    assert sets["b"]["other_sets"] == 6
    from tests.test_web import make_client

    with make_client(unraid) as client:
        page = " ".join(client.get("/archives").text.split())
    assert "copy of " in page and "Shares about" in page


def test_the_sample_estimates_overlap_of_big_sets():
    rnd = [int.from_bytes(os.urandom(8), "big") for _ in range(60_000)]
    a, b = rnd[:40_000], rnd[20_000:]                 # 20,000 blocks in common of 60,000
    sa, sb = backups.merge([], a), backups.merge([], b)
    na = backups.estimate(sa, len(a))
    assert abs(na - 40_000) < 40_000 * 0.06
    j, both = backups.shared(sa, sb, 40_000, 40_000)
    assert abs(both - 20_000) < 20_000 * 0.15 and 0.25 < j < 0.42


def test_block_rows_an_older_scan_wrote_are_removed(unraid, conn, backed_up):
    scan(unraid)
    vol = conn.execute("SELECT f.id, f.root_id FROM backup_volumes v JOIN files f ON f.id = v.file_id "
                       "WHERE v.kind = 'dblock' LIMIT 1").fetchone()
    # what 0.48 wrote for a dblock: an archives row and a row per block
    conn.execute("INSERT INTO archives(file_id, kind, members, unpacked, indexed_at, version) "
                 "VALUES (?, 'zip', 2, 10, 0, 2)", (vol["id"],))
    for i in range(2):
        conn.execute("INSERT INTO files(root_id, dir, name, container_id, size, mtime_ns, dev, inode, nlink, ext, "
                     "last_seen_run) VALUES (?, '', ?, ?, 5, 0, 0, 0, 1, '', 1)", (vol["root_id"], f"blk{i}", vol["id"]))
    conn.execute("DELETE FROM backup_volumes WHERE file_id = ?", (vol["id"],))  # as before this version
    scan(unraid)
    assert conn.execute("SELECT COUNT(*) FROM files WHERE container_id = ?", (vol["id"],)).fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM archives").fetchone()[0] == 0


def test_a_set_that_lost_a_version_is_read_again(unraid, conn, backed_up):
    m = backed_up
    duplicati_set(m / "disk2/Backups/dup", {"/source/Docs/extra.txt": os.urandom(100)}, stamps=("20240202T000000Z",))
    scan(unraid)
    assert conn.execute("SELECT files FROM backup_sets").fetchone()[0] == 4
    (m / "disk2/Backups/dup/duplicati-20240202T000000Z.dlist.zip").unlink()  # Duplicati's retention removed it
    scan(unraid)
    s = conn.execute("SELECT files, versions, stale FROM backup_sets").fetchone()
    assert (s["files"], s["versions"], s["stale"]) == (3, 1, 0)


def test_a_zip_named_like_a_volume_without_a_manifest_is_an_ordinary_archive(unraid, conn):
    m = unraid.mnt
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("holiday/a.txt", b"hello there")
    write(m / "disk2/Backups/odd-b1234.dblock.zip", buf.getvalue())
    (m / "user/Backups").mkdir(exist_ok=True)
    db.set_settings(conn, {"shares": ["Backups"], "archives_everywhere": True})
    scan(unraid)
    assert conn.execute("SELECT kind, set_id FROM backup_volumes").fetchone()[:] == ("other", None)
    assert conn.execute("SELECT members FROM archives").fetchone()[0] == 1


def test_archives_are_paced_by_what_is_read_from_disk(tmp_path, monkeypatch):
    """A zip of 4 MB of zeros is a few KB on disk: pacing charges the few KB."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("zeros.bin", bytes(4 * 1024 * 1024))
    p = write(tmp_path / "z.zip", buf.getvalue())
    spent = []
    monkeypatch.setattr(pace, "spend", lambda n, files=0: spent.append(n))
    from deedoop.archives import read_archive

    st = p.stat()
    members = read_archive(str(p), Expected(st.st_size, st.st_mtime_ns))
    assert members[0].size == 4 * 1024 * 1024
    assert sum(spent) <= 2 * st.st_size < 1024 * 1024


def test_paced_file_charges_each_read(tmp_path, monkeypatch):
    spent = []
    monkeypatch.setattr(pace, "spend", lambda n, files=0: spent.append(n))
    f = PacedFile(io.BytesIO(b"x" * 100))
    f.read(10)
    f.read()
    assert spent == [10, 90]


def test_the_archives_page_shows_backup_sets(unraid, conn, backed_up):
    from tests.test_web import make_client

    scan(unraid)
    with make_client(unraid) as client:
        page = " ".join(client.get("/archives").text.split())
    assert "Backup sets" in page and "/Backups/dup" in page and "Duplicati" in page
    assert "1 probably" in page and "1 surely" in page
    assert "No archive opened yet" not in page
