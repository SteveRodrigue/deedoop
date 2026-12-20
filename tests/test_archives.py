import io
import json
import os
import tarfile
import time
import zipfile

import pytest
from PIL import Image

from deedoop import db, totals
from deedoop.archives import match_sidecars, parse_sidecar, sidecar_base, takeout_part
from tests.conftest import scan, write
from tests.test_images import jpeg, photo


def sidecar(title, ts=1546300800, lat=45.5, lon=-73.6):
    return json.dumps({"title": title, "photoTakenTime": {"timestamp": str(ts)},
                       "geoData": {"latitude": lat, "longitude": lon}}).encode()


def make_zip(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in entries.items():
            z.writestr(name, data)
    return buf.getvalue()


def make_tgz(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as t:
        for name, data in entries.items():
            ti = tarfile.TarInfo(name)
            ti.size = len(data)
            ti.mtime = 1_600_000_000
            t.addfile(ti, io.BytesIO(data))
    return buf.getvalue()


# -- unit: Takeout naming --------------------------------------------------------


def test_takeout_part_names():
    assert takeout_part("takeout-20240301T101010Z-001.zip") == ("takeout-20240301t101010z", 1)
    assert takeout_part("takeout-20240301T101010Z-012.tgz") == ("takeout-20240301t101010z", 12)
    assert takeout_part("holiday.zip") is None


@pytest.mark.parametrize("name,base,counter", [
    ("IMG_1.JPG.json", "IMG_1.JPG", ""),
    ("IMG_1.JPG.supplemental-metadata.json", "IMG_1.JPG", ""),
    ("IMG_1.JPG.supplemental-metad.json", "IMG_1.JPG", ""),
    ("IMG_1.JPG.suppl.json", "IMG_1.JPG", ""),
    ("IMG_1.JPG(1).json", "IMG_1.JPG", "(1)"),
    ("IMG_1.JPG.supplemental-metadata(2).json", "IMG_1.JPG", "(2)"),
])
def test_sidecar_base(name, base, counter):
    assert sidecar_base(name) == (base, counter)


def test_match_sidecars_google_rules():
    names = {"IMG_1.JPG": 1, "IMG_1(1).JPG": 2, "IMG_1-edited.JPG": 3,
             "Screenshot_20190101-123456_A_very_long_application_name.png": 4, "VID_9.MP4": 5}
    jsons = {
        "IMG_1.JPG.supplemental-metadata.json": (10, {"title": "IMG_1.JPG"}),
        "IMG_1.JPG(1).json": (11, {"title": "IMG_1.JPG"}),
        "Screenshot_20190101-123456_A_very_long_applicat.json": (12, {"title": "Screenshot_20190101-123456_A_very_long_application_name.png"}),
        "VID_9.MP4.json": (13, {"title": "VID_9.MP4"}),
        "unrelated.jpg.json": (14, {"title": "unrelated.jpg"}),
    }
    assert match_sidecars(names, jsons) == {1: 10, 2: 11, 3: 10, 4: 12, 5: 13}


def test_parse_sidecar():
    s = parse_sidecar(sidecar("a.jpg", ts=0 + 1546300800))
    assert s["title"] == "a.jpg" and s["taken_at"] == "2019-01-01 00:00:00" and s["lat"] == 45.5
    assert parse_sidecar(json.dumps({"title": "Trip", "albumData": {}}).encode()) is None  # album metadata.json
    assert parse_sidecar(b"not json") is None
    no_geo = parse_sidecar(json.dumps({"title": "x", "photoTakenTime": {"timestamp": "1"},
                                       "geoData": {"latitude": 0.0, "longitude": 0.0}}).encode())
    assert no_geo["lat"] is None


# -- scanning ----------------------------------------------------------------------


@pytest.fixture
def takeout(unraid, conn):
    """Loose photos on disk1, a two-part Takeout, a tar.gz with a nested zip, on disk2."""
    m = unraid.mnt
    a, b_img, c = jpeg(photo(31), exif={0x010F: "Canon"}), photo(32), jpeg(photo(33))
    b_disk = jpeg(b_img, exif={0x010F: "Canon", 0x0132: "2019:05:05 10:00:00"})
    b_takeout = jpeg(b_img, exif={0x010F: "Canon"})  # Google rewrote the metadata
    doc = os.urandom(70_000)
    write(m / "disk1/Photos/2019/IMG_0001.JPG", a)
    write(m / "disk1/Photos/2019/IMG_0002.JPG", b_disk)
    write(m / "disk1/Docs/report.pdf", doc)
    (m / "disk1/Docs").mkdir(exist_ok=True)
    gp = "Takeout/Google Photos/Photos from 2019/"
    write(m / "disk2/Backups/Takeout/takeout-20240301T101010Z-001.zip", make_zip({
        gp + "IMG_0001.JPG": a,
        gp + "IMG_0001.JPG.supplemental-metadata.json": sidecar("IMG_0001.JPG"),
        gp + "IMG_0002.JPG": b_takeout,
        gp + "IMG_0002(1).JPG": b_takeout,
        gp + "IMG_0002.JPG(1).json": sidecar("IMG_0002.JPG"),
        gp + "IMG_0003.JPG": c,
        "Takeout/Google Photos/Trip/metadata.json": json.dumps({"title": "Trip"}).encode(),
    }))
    write(m / "disk2/Backups/Takeout/takeout-20240301T101010Z-002.zip", make_zip({
        gp + "IMG_0003.JPG.json": sidecar("IMG_0003.JPG", ts=1546387200),
    }))
    inner = make_zip({"old/e.bin": os.urandom(5000), "old/a.jpg": a})
    write(m / "disk2/Backups/Takeout/laptop.tar.gz", make_tgz({"docs/report.pdf": doc, "inner.zip": inner}))
    write(m / "disk2/Backups/elsewhere.zip", make_zip({"x.jpg": a}))
    db.set_settings(conn, {"shares": ["Photos", "Docs", "Backups"],
                            "takeout_paths": [str(m / "user/Backups/Takeout")]})
    (m / "user/Backups").mkdir(exist_ok=True)
    return m


def test_archives_are_indexed_in_place(unraid, conn, takeout):
    s = scan(unraid)
    arcs = {r["name"]: r for r in conn.execute(
        "SELECT f.name, a.* FROM archives a JOIN files f ON f.id = a.file_id")}
    assert set(arcs) == {"takeout-20240301T101010Z-001.zip", "takeout-20240301T101010Z-002.zip", "laptop.tar.gz"}
    assert "elsewhere.zip" not in arcs  # outside the Takeout folders
    p1, p2 = arcs["takeout-20240301T101010Z-001.zip"], arcs["takeout-20240301T101010Z-002.zip"]
    assert p1["takeout_set"] == p2["takeout_set"] and (p1["part"], p2["part"]) == (1, 2)
    assert arcs["laptop.tar.gz"]["members"] == 4  # report.pdf, inner.zip and its 2 members
    assert s["archives"] == 3
    # nothing was extracted: the folder holds exactly what we wrote
    assert sorted(p.name for p in (takeout / "disk2/Backups/Takeout").iterdir()) == [
        "laptop.tar.gz", "takeout-20240301T101010Z-001.zip", "takeout-20240301T101010Z-002.zip"]


def test_members_keep_their_full_hash_only(unraid, conn, takeout):
    """A member is read whole, so its BLAKE3 is all that finds its copies: no
    quick hash (partial) is kept for it (8M rows nothing read, on a large index)."""
    scan(unraid)
    kinds = {r[0] for r in conn.execute(
        "SELECT DISTINCT h.kind FROM files f JOIN hashes h ON h.file_id = f.id WHERE f.container_id != 0")}
    assert "blake3" in kinds and "partial" not in kinds
    # files on disk still get one where they share a size with another copy
    assert conn.execute("SELECT 1 FROM files f JOIN hashes h ON h.file_id = f.id AND h.kind = 'partial' "
                        "WHERE f.container_id = 0 LIMIT 1").fetchone()


def test_members_join_duplicate_groups_without_inflating_waste(unraid, conn, takeout):
    scan(unraid)
    rows = conn.execute(
        """SELECT g.method, g.copies, g.wasted, COUNT(*) AS n, SUM(f.container_id != 0) AS members
           FROM groups g JOIN group_members gm ON gm.group_id = g.id JOIN files f ON f.id = gm.file_id
           GROUP BY g.id ORDER BY g.method, n DESC""").fetchall()
    exact = [tuple(r)[1:] for r in rows if r["method"] == "exact"]
    # photo A: 1 loose + Takeout + nested zip; one loose copy, so nothing to reclaim
    assert (3, 0, 3, 2) in exact
    # report.pdf: loose + tar member
    assert (2, 0, 2, 1) in exact
    image = [tuple(r)[1:] for r in rows if r["method"] == "image"]
    assert image and image[0][2] == 3 and image[0][1] == 0  # B on disk + 2 Takeout copies


def test_coverage_report(unraid, conn, takeout):
    scan(unraid)
    cov = {r["name"]: r for r in conn.execute(
        "SELECT f.name, a.* FROM archives a JOIN files f ON f.id = a.file_id")}
    p1 = cov["takeout-20240301T101010Z-001.zip"]
    # IMG_0001 exact, IMG_0002 and IMG_0002(1) same photo, IMG_0003 new; JSON sidecars not counted
    assert (p1["media_members"], p1["cov_exact"], p1["cov_image"], p1["cov_new"]) == (4, 1, 2, 1)
    lap = cov["laptop.tar.gz"]
    # report.pdf exact, inner a.jpg exact, e.bin new (inner.zip itself is not counted)
    assert (lap["media_members"], lap["cov_exact"], lap["cov_new"]) == (3, 2, 1)


def test_sidecars_pair_across_takeout_parts(unraid, conn, takeout):
    s = scan(unraid)
    pairs = {r[0]: r[1] for r in conn.execute(
        "SELECT f.name, j.name FROM sidecars s JOIN files f ON f.id = s.file_id JOIN files j ON j.id = s.json_file_id")}
    assert pairs == {
        "IMG_0001.JPG": "IMG_0001.JPG.supplemental-metadata.json",
        "IMG_0002(1).JPG": "IMG_0002.JPG(1).json",
        "IMG_0003.JPG": "IMG_0003.JPG.json",  # the JSON is in part 2
    }
    assert s["sidecars"] == 3


def test_changed_and_deleted_archives(unraid, conn, takeout):
    scan(unraid)
    tgz = takeout / "disk2/Backups/Takeout/laptop.tar.gz"
    write(tgz, make_tgz({"only.txt": b"hello there"}), mtime=time.time() + 5)
    scan(unraid)
    names = {r[0] for r in conn.execute(
        "SELECT m.name FROM files m JOIN files a ON a.id = m.container_id WHERE a.name = 'laptop.tar.gz'")}
    assert names == {"only.txt"}
    assert conn.execute("SELECT COUNT(*) FROM files WHERE name = 'e.bin'").fetchone()[0] == 0  # nested ones too
    tgz.unlink()
    scan(unraid)
    # the archive and its members are dropped from the index (prune.py)
    assert conn.execute("SELECT COUNT(*) FROM files WHERE name IN ('only.txt', 'laptop.tar.gz')").fetchone()[0] == 0


def test_archives_everywhere_and_broken_archives(unraid, conn, takeout):
    write(takeout / "disk2/Backups/broken.zip", b"PK\x03\x04 this is not really a zip")
    db.set_settings(conn, {"archives_everywhere": True})
    scan(unraid)
    errs = {r[0]: r[1] for r in conn.execute(
        "SELECT f.name, a.error FROM archives a JOIN files f ON f.id = a.file_id")}
    assert "elsewhere.zip" in errs and errs["elsewhere.zip"] is None
    assert errs["broken.zip"] and "BadZipFile" in errs["broken.zip"]


def test_takeout_found_without_any_folder_set(unraid, conn, takeout):
    """Nobody has to know about Takeout folders: downloads named takeout-… are opened
    wherever they are, and unzipped Takeout folders give their dates, with no folder
    listed in Setup. Other archives stay closed unless "Every archive" is chosen."""
    m = takeout
    a = jpeg(photo(41))
    write(m / "disk2/Backups/Downloads/takeout-20250101T000000Z-001.zip", make_zip({
        "Takeout/Google Photos/2020/IMG_9.JPG": a}))
    write(m / "disk2/Backups/Downloads/takeout-20250202T000000Z.tgz", make_tgz({"Takeout/Drive/notes.txt": b"n" * 5000}))
    write(m / "disk1/Photos/Old/Takeout/Google Photos/2018/IMG_5.JPG", jpeg(photo(42)))
    write(m / "disk1/Photos/Old/Takeout/Google Photos/2018/IMG_5.JPG.json", sidecar("IMG_5.JPG", ts=1514764800))
    write(m / "disk1/Photos/Elsewhere/IMG_6.JPG.json", sidecar("IMG_6.JPG"))  # not in a Takeout folder
    db.set_settings(conn, {"takeout_paths": []})
    scan(unraid)
    arcs = {r[0]: r[1] for r in conn.execute("SELECT f.name, a.takeout_set FROM archives a JOIN files f ON f.id = a.file_id")}
    assert {"takeout-20240301T101010Z-001.zip", "takeout-20240301T101010Z-002.zip",
            "takeout-20250101T000000Z-001.zip", "takeout-20250202T000000Z.tgz"} <= set(arcs)
    assert "laptop.tar.gz" not in arcs and "elsewhere.zip" not in arcs  # not Takeout: closed
    assert arcs["takeout-20250202T000000Z.tgz"]  # a single-part download is a Takeout set too
    sidecars = {r[0] for r in conn.execute("SELECT f.name FROM sidecar_json s JOIN files f ON f.id = s.file_id")}
    assert "IMG_5.JPG.json" in sidecars and "IMG_6.JPG.json" not in sidecars

    db.set_settings(conn, {"archives_everywhere": True})
    scan(unraid)
    names = {r[0] for r in conn.execute("SELECT f.name FROM archives a JOIN files f ON f.id = a.file_id")}
    assert {"laptop.tar.gz", "elsewhere.zip"} <= names


def test_takeout_skipped_before_is_opened_by_the_next_scan(unraid, conn, takeout):
    """A Takeout zip an earlier scan indexed but never opened (outside the listed
    folders before 0.16.0, or with the scanner off) is opened by the next scan,
    although the file itself has not changed: an archive with no row in the
    archives table is always a candidate."""
    m = takeout
    write(m / "disk2/Backups/Downloads/takeout-20250101T000000Z-001.zip", make_zip({
        "Takeout/Google Photos/2020/IMG_9.JPG": jpeg(photo(43))}))
    write(m / "disk1/Photos/Old/Takeout/Google Photos/2018/IMG_5.JPG.json", sidecar("IMG_5.JPG"))
    db.set_settings(conn, {"scanners": {"archive": False}})
    scan(unraid)
    assert conn.execute("SELECT COUNT(*) FROM archives").fetchone()[0] == 0
    db.set_settings(conn, {"scanners": {"archive": True}, "takeout_paths": []})
    scan(unraid)
    names = {r[0] for r in conn.execute("SELECT f.name FROM archives a JOIN files f ON f.id = a.file_id")}
    assert "takeout-20250101T000000Z-001.zip" in names
    assert conn.execute("SELECT COUNT(*) FROM sidecar_json s JOIN files f ON f.id = s.file_id "
                        "WHERE f.name = 'IMG_5.JPG.json'").fetchone()[0] == 1


def test_takeout_name_rules():
    from deedoop.archive_index import in_takeout_folder, is_takeout_download

    assert is_takeout_download("takeout-20240301T101010Z-001.zip")
    assert is_takeout_download("Takeout-20240301T101010Z.tgz")
    assert not is_takeout_download("takeout-notes.txt") and not is_takeout_download("holiday.zip")
    assert in_takeout_folder("/mnt/user/Photos/Takeout/Google Photos/a.json")
    assert not in_takeout_folder("/mnt/user/Photos/Takeout.json") and not in_takeout_folder("/mnt/user/Takeouts/a.json")


def test_archive_card_choice(unraid, conn):
    """Setup's one archive choice is stored as the two settings it replaced; older
    forms that post scan_archive and archives_everywhere still work."""
    from tests.test_web import make_client

    def post(client, **extra):
        data = {"disk_mode": "single", "schedule_start": "01:00", "schedule_end": "07:00", **extra}
        return client.post("/setup/settings", data=data, follow_redirects=True)

    with make_client(unraid) as client:
        def s():
            return db.get_settings(conn)

        r = client.get("/setup")
        assert "Google Takeout only" in r.text and "Every archive" in r.text
        assert "Open archives in every scanned folder" not in r.text
        post(client, archive_scope="every")
        assert s()["scanners"]["archive"] and s()["archives_everywhere"]
        post(client, archive_scope="off")
        assert not s()["scanners"]["archive"] and s()["archives_everywhere"]  # kept for when it comes back on
        post(client, archive_scope="takeout")
        assert s()["scanners"]["archive"] and not s()["archives_everywhere"]
        post(client, scan_archive="1", archives_everywhere="1")
        assert s()["scanners"]["archive"] and s()["archives_everywhere"]
        r = post(client, archive_scope="sometimes")
        assert "Unknown archive choice" in r.text and s()["archives_everywhere"]


def test_7z_members(unraid, conn, tmp_path):
    py7zr = pytest.importorskip("py7zr")
    m = unraid.mnt
    data = os.urandom(90_000)
    write(m / "disk1/Photos/x.bin", data)
    src = tmp_path / "src"
    (src / "d").mkdir(parents=True)
    (src / "d/x-copy.bin").write_bytes(data)
    (src / "empty.txt").write_bytes(b"")
    (m / "disk2/Photos").mkdir(parents=True, exist_ok=True)
    with py7zr.SevenZipFile(m / "disk2/Photos/pack.7z", "w") as z:
        z.writeall(src, arcname="")
    db.set_settings(conn, {"shares": ["Photos"], "archives_everywhere": True})
    scan(unraid)
    names = {r[0] for r in conn.execute("SELECT name FROM files WHERE container_id != 0")}
    assert {"x-copy.bin", "empty.txt"} <= names
    assert conn.execute("SELECT cov_exact FROM archives").fetchone()[0] == 1


def test_archive_pages(unraid, conn, takeout):
    from tests.test_web import make_client

    scan(unraid)
    totals.refresh(conn, "scan", None, ["disks"])  # what the worker does after a scan job
    with make_client(unraid) as client:
        setup_page = " ".join(client.get("/setup").text.split())
        assert "1 Takeout download (2 archives)" in setup_page
        r = client.get("/archives")
        assert r.status_code == 200
        assert "takeout-20240301T101010Z" in r.text and "2 parts" in r.text and "laptop.tar.gz" in r.text
        pid = conn.execute("SELECT id FROM files WHERE name = 'takeout-20240301T101010Z-002.zip'").fetchone()[0]
        r = client.get(f"/archives/{pid}")  # any part opens the whole set
        assert r.status_code == 200
        assert "Photos from 2019" in r.text and "IMG_0003.JPG" in r.text  # the one photo not on disk
        assert "2019-01-02" in r.text  # its date comes from the JSON in the other part
        assert "IMG_0001.JPG" not in r.text.split('id="files"')[1]
        r = client.get(f"/archives/{pid}?status=all&album=Photos+from+2019")
        assert "IMG_0001.JPG" in r.text and "Already on disk" in r.text
        # a member's thumbnail is read from the zip without extracting it
        mid = conn.execute("SELECT id FROM files WHERE name = 'IMG_0003.JPG' AND container_id != 0").fetchone()[0]
        r = client.get(f"/thumb/{mid}")
        assert r.headers["content-type"] == "image/jpeg"
        r = client.get(f"/file/{mid}")
        assert "Inside archive" in r.text and "takeout-20240301T101010Z-001.zip" in r.text
        assert "Takeout JSON" in r.text
        # duplicates: archive-only copies are hidden until asked for, and members are labelled
        r = client.get("/duplicates")
        assert "in archive" not in r.text
        r = client.get("/duplicates?archives=1")
        assert "in archive" in r.text and "laptop.tar.gz › docs/report.pdf" in r.text
        rows = client.get("/export/duplicates.csv?archives=1").text
        assert "laptop.tar.gz › inner.zip › old/a.jpg" in rows
        # Organize picks loose files only
        r = client.get("/reorganize?loc=share:Backups&dir=Takeout&template=Photos/{name}")
        assert "laptop.tar.gz" in r.text and "IMG_0003" not in r.text


def test_a_big_archive_reports_how_far_in_it_is(tmp_path):
    # A 50 GB Takeout zip is one file for hours: the progress moves while it is read.
    from deedoop.archives import read_archive
    from deedoop.hashing import Expected

    p = tmp_path / "takeout-001.zip"
    p.write_bytes(make_zip({f"Takeout/f{i}.bin": os.urandom(1 << 20) for i in range(4)}))
    st = p.stat()
    seen: list[int] = []
    members = read_archive(str(p), Expected(st.st_size, st.st_mtime_ns), on_position=seen.append)
    assert len(members) == 4
    assert len(seen) > 4 and seen == sorted(seen)  # moves forward, several times per member
    assert 0 < seen[-1] <= st.st_size


def test_tar_names_that_are_not_utf8_are_kept_and_do_not_stop_the_disk(unraid, conn, takeout):
    # A user's backup of Python's test folder holds tars with Latin-1 names
    # (like Lib/test/testtar.tar): tarfile gives them back with surrogates,
    # which SQLite refuses, and that stopped the whole disk's scan.
    b = io.BytesIO()
    with tarfile.open(fileobj=b, mode="w", format=tarfile.GNU_FORMAT, encoding="latin-1") as t:
        ti = tarfile.TarInfo("ustar/umlauts-\xc4\xd6\xdc")
        ti.size = 5000
        t.addfile(ti, io.BytesIO(b"u" * 5000))
    write(unraid.mnt / "disk2/Backups/Downloads/takeout-20250303T000000Z.tar", b.getvalue())
    db.set_settings(conn, {"takeout_paths": []})
    scan(unraid)
    names = {r[0] for r in conn.execute("SELECT name FROM files WHERE container_id != 0")}
    assert "umlauts-ÄÖÜ" in names


def test_a_folder_name_that_is_not_utf8_is_skipped_with_a_warning(unraid, conn, takeout):
    bad = os.fsencode(str(unraid.mnt / "disk1/Photos")) + b"/Caf\xe9"
    os.makedirs(bad, exist_ok=True)
    with open(bad + b"/menu.txt", "wb") as f:
        f.write(b"m" * 5000)
    write(unraid.mnt / "disk1/Photos/ok/fine.txt", b"f" * 5000)
    from deedoop.control import Control, Status
    from deedoop.engine import ScanContext, run_scan

    st = Status()
    run_scan(ScanContext(unraid.db_path, unraid.mnt, db.enqueue_job(conn, "scan"), Control(), st))
    names = {r[0] for r in conn.execute("SELECT name FROM files")}
    assert "fine.txt" in names and "menu.txt" not in names
    logged = [m for _, _, m in st.log_since(0)[0]]
    assert any("Caf\\xe9" in m and "not valid UTF-8" in m for m in logged)


def _odd_exif_jpeg(im, orientation: int = 6) -> bytes:
    """A JPEG whose EXIF stores XResolution as raw bytes, as a photo in a user's
    Takeout did: Pillow's exif_transpose raised "TypeError: bad operand type
    for abs(): 'bytes'" when it rewrote that EXIF."""
    import struct

    entries = [(0x0112, 3, 1, struct.pack("<HH", orientation, 0)), (282, 7, 2, b"\x01\x02\x00\x00")]
    tiff = b"II*\x00" + struct.pack("<I", 8) + struct.pack("<H", len(entries))
    for tag, typ, count, value in entries:
        tiff += struct.pack("<HHI", tag, typ, count) + value
    tiff += struct.pack("<I", 0)
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=90, exif=b"Exif\x00\x00" + tiff)
    return buf.getvalue()


def test_a_photo_with_odd_exif_is_hashed_upright():
    from deedoop.similar import similar_hashes

    im = photo(51)
    odd = similar_hashes(_odd_exif_jpeg(im))
    assert "phash" in odd, odd
    # orientation 6 is a quarter turn: the hash is (nearly) the one of the turned photo

    def dist(a: bytes, b: bytes) -> int:
        return bin(int.from_bytes(a) ^ int.from_bytes(b)).count("1")

    turned = similar_hashes(jpeg(im.transpose(Image.Transpose.ROTATE_270)))["phash"]
    as_stored = similar_hashes(jpeg(im))["phash"]
    assert dist(odd["phash"], turned) <= 6 < dist(odd["phash"], as_stored)


def test_a_photo_with_odd_exif_does_not_lose_its_takeout_zip(unraid, conn, takeout):
    # v0.17.0 logged "takeout-...-001.zip: TypeError: bad operand type for abs():
    # 'bytes'" and indexed none of the zip's members.
    write(unraid.mnt / "disk2/Backups/Downloads/takeout-20240526T212350Z-001.zip", make_zip({
        "Takeout/Google Photos/2024/odd.jpg": _odd_exif_jpeg(photo(52)),
        "Takeout/Google Photos/2024/fine.jpg": jpeg(photo(53)),
    }))
    db.set_settings(conn, {"takeout_paths": []})
    scan(unraid)
    row = conn.execute("SELECT a.error, a.members FROM archives a JOIN files f ON f.id = a.file_id "
                       "WHERE f.name = 'takeout-20240526T212350Z-001.zip'").fetchone()
    assert row["error"] is None and row["members"] == 2
    kinds = {r[0] for r in conn.execute(
        "SELECT h.kind FROM hashes h JOIN files f ON f.id = h.file_id WHERE f.name = 'odd.jpg'")}
    assert {"img_exact", "phash"} <= kinds


def test_an_archive_that_failed_on_odd_exif_is_opened_again(unraid, conn, takeout):
    from deedoop.archive_index import archive_candidates

    zip_path = unraid.mnt / "disk2/Backups/Downloads/takeout-20240526T212350Z-001.zip"
    write(zip_path, make_zip({"Takeout/Google Photos/2024/odd.jpg": _odd_exif_jpeg(photo(54))}))
    db.set_settings(conn, {"takeout_paths": []})
    scan(unraid)
    fid = conn.execute("SELECT id FROM files WHERE name = ?", (zip_path.name,)).fetchone()[0]
    settings = db.get_settings(conn)
    assert fid not in {r["id"] for r in archive_candidates(conn, settings)}
    # as an older version left it: failed as a whole
    conn.execute("UPDATE archives SET error = ?, members = 0 WHERE file_id = ?",
                 ("TypeError: bad operand type for abs(): 'bytes'", fid))
    assert fid in {r["id"] for r in archive_candidates(conn, settings)}
    conn.execute("UPDATE archives SET error = 'BadZipFile: File is not a zip file' WHERE file_id = ?", (fid,))
    assert fid not in {r["id"] for r in archive_candidates(conn, settings)}  # really damaged: not read again


def _scan_log(cfg) -> list[str]:
    from deedoop.control import Control, Status
    from deedoop.engine import ScanContext, run_scan

    c = db.connect(cfg.db_path)
    try:
        jid = db.enqueue_job(c, "scan")
    finally:
        c.close()
    st = Status()
    run_scan(ScanContext(cfg.db_path, cfg.mnt, jid, Control(), st))
    return [m for _, _, m in st.recent_log(500)]


def _count_opens(monkeypatch):
    from deedoop import archive_index

    real, opened = archive_index.stream_archive, []

    def spy(path, *a, **k):
        opened.append(os.path.basename(path))
        return real(path, *a, **k)

    monkeypatch.setattr(archive_index, "stream_archive", spy)
    return opened


def test_each_archive_is_opened_once_and_not_again_while_unchanged(unraid, conn, monkeypatch):
    # a Takeout download inside a listed Takeout folder, with "every archive" on:
    # three reasons to open it, one opening
    write(unraid.mnt / "disk2/Photos/Takeout/takeout-20240526T212350Z-001.zip",
          make_zip({"Takeout/Google Photos/a.jpg": jpeg(photo(3))}))
    write(unraid.mnt / "disk1/Photos/other.zip", make_zip({"x.txt": b"hello"}))
    db.set_settings(conn, {"shares": ["Photos"], "archives_everywhere": True, "takeout_paths": ["/mnt/user/Photos"]})
    opened = _count_opens(monkeypatch)
    scan(unraid)
    assert sorted(opened) == ["other.zip", "takeout-20240526T212350Z-001.zip"]
    opened.clear()
    scan(unraid)
    assert opened == []


def test_a_new_device_number_is_not_a_changed_file(unraid, conn, monkeypatch):
    # btrfs and ZFS give a disk a device number when it mounts; after a reboot
    # it can differ. The files are the same: keep their archive contents and hashes.
    write(unraid.mnt / "disk1/Photos/other.zip", make_zip({"x.txt": b"hello"}))
    write(unraid.mnt / "disk2/Photos/copy.zip", make_zip({"x.txt": b"hello"}))
    db.set_settings(conn, {"shares": ["Photos"], "archives_everywhere": True})
    scan(unraid)
    hashes = conn.execute("SELECT COUNT(*) FROM hashes").fetchone()[0]
    assert hashes
    real_dev = conn.execute("SELECT dev FROM files WHERE name = 'other.zip'").fetchone()[0]
    conn.execute("UPDATE files SET dev = dev + 1 WHERE container_id = 0")  # as the index knew it before a reboot
    opened = _count_opens(monkeypatch)
    scan(unraid)
    assert opened == []
    assert conn.execute("SELECT COUNT(*) FROM hashes").fetchone()[0] == hashes
    assert conn.execute("SELECT dev FROM files WHERE name = 'other.zip'").fetchone()[0] == real_dev
    assert conn.execute("SELECT COUNT(*) FROM archives").fetchone()[0] == 2


def test_a_size_change_still_opens_the_archive_again(unraid, conn, monkeypatch):
    z = unraid.mnt / "disk1/Photos/other.zip"
    write(z, make_zip({"x.txt": b"hello"}))
    db.set_settings(conn, {"shares": ["Photos"], "archives_everywhere": True})
    scan(unraid)
    write(z, make_zip({"x.txt": b"hello", "y.txt": b"more"}))
    opened = _count_opens(monkeypatch)
    scan(unraid)
    assert opened == ["other.zip"]
    assert conn.execute("SELECT members FROM archives").fetchone()[0] == 2


def test_a_busy_index_does_not_lose_an_archive_that_was_read(unraid, conn, monkeypatch):
    import sqlite3

    from deedoop import archive_index

    write(unraid.mnt / "disk1/Photos/other.zip", make_zip({"x.txt": b"hello"}))
    db.set_settings(conn, {"shares": ["Photos"], "archives_everywhere": True})
    real, calls = archive_index.ArchiveSaver._write, []

    def busy_once(*a, **k):
        calls.append(1)
        if len(calls) == 1:
            raise sqlite3.OperationalError("database is locked")
        return real(*a, **k)

    monkeypatch.setattr(archive_index.ArchiveSaver, "_write", busy_once)
    opened = _count_opens(monkeypatch)
    log = _scan_log(unraid)
    assert opened == ["other.zip"] and len(calls) == 2
    assert tuple(conn.execute("SELECT members, error FROM archives").fetchone()) == (1, None)
    assert any("index is busy" in m for m in log)


def test_the_scan_log_says_why_an_archive_is_opened_again(unraid, conn, monkeypatch):
    write(unraid.mnt / "disk1/Photos/other.zip", make_zip({"x.txt": b"hello"}))
    db.set_settings(conn, {"shares": ["Photos"], "archives_everywhere": True})
    scan(unraid)
    conn.execute("UPDATE archives SET error = ?", ("TypeError: bad operand type for abs(): 'bytes'",))
    log = _scan_log(unraid)
    assert any("opening it again, the last try failed on the photo EXIF bug" in m for m in log)


def test_7z_repeated_and_refused_names_keep_their_members(tmp_path, monkeypatch):
    """Issue #90: py7zr names its writers after its own output path ("_0" added
    to a repeated name), so those members lost their name, size and date, and
    one name it refused failed the whole archive."""
    import py7zr
    import py7zr.helpers
    import py7zr.py7zr

    from deedoop.archives import read_archive
    from deedoop.hashing import Expected

    p = tmp_path / "a.7z"
    with py7zr.SevenZipFile(p, "w") as z:
        z.writestr(b"first", "docs/a.txt")
        z.writestr(b"second version", "docs/a.txt")
        z.writestr(b"refused", "docs/odd.txt")
        z.writestr(b"ok", "docs/b.txt")
    real = py7zr.helpers.get_sanitized_output_path

    def refuses_odd(name, path):
        if "odd" in name:
            raise py7zr.Bad7zFile(f"Specified path is bad: {name}")
        return real(name, path)

    for mod in (py7zr.helpers, py7zr.py7zr):
        monkeypatch.setattr(mod, "get_sanitized_output_path", refuses_odd)
    st = p.stat()
    members = read_archive(str(p), Expected(st.st_size, st.st_mtime_ns))
    got = sorted((m.path, m.size, m.error is None) for m in members)
    assert got == [("docs/a.txt", 5, True), ("docs/a.txt", 14, True), ("docs/b.txt", 2, True),
                   ("docs/odd.txt", 7, False)]


def test_archive_members_shows_small_json_in_non_takeout_and_hides_in_takeout(unraid, conn):
    """Small .json files are hidden in Takeout archives (sidecars/metadata)
    but remain visible in non-Takeout archives, matching not_counted()."""
    from deedoop import queries
    from tests.test_web import make_client

    m = unraid.mnt
    write(m / "disk1/Photos/project.zip", make_zip({
        "config/settings.json": b'{"theme": "dark"}',
        "readme.txt": b"hello",
    }))
    write(m / "disk1/Photos/Takeout/takeout-20240301T101010Z-001.zip", make_zip({
        "Takeout/Google Photos/Trip/IMG_0001.JPG": jpeg(photo(1)),
        "Takeout/Google Photos/Trip/IMG_0001.JPG.json": sidecar("IMG_0001.JPG"),
        "Takeout/Google Photos/Trip/metadata.json": b'{"title": "Trip"}',
    }))
    db.set_settings(conn, {"shares": ["Photos"], "archives_everywhere": True})
    scan(unraid)

    proj_id = conn.execute("SELECT id FROM files WHERE name = 'project.zip'").fetchone()[0]
    proj_names = {r["name"] for r in queries.archive_members(conn, queries.archive_parts(conn, proj_id))}
    assert proj_names == {"settings.json", "readme.txt"}

    tk_id = conn.execute("SELECT id FROM files WHERE name = 'takeout-20240301T101010Z-001.zip'").fetchone()[0]
    tk_names = {r["name"] for r in queries.archive_members(conn, queries.archive_parts(conn, tk_id))}
    assert tk_names == {"IMG_0001.JPG"}

    with make_client(unraid) as client:
        r = client.get(f"/archives/{proj_id}?status=all")
        assert r.status_code == 200 and "settings.json" in r.text
        r = client.get(f"/archives/{tk_id}?status=all")
        assert r.status_code == 200 and "metadata.json" not in r.text and "IMG_0001.JPG.json" not in r.text


def test_archive_members_sql_pagination_and_summary(unraid, conn):
    """M3: archive_members() supports SQL limit/offset/status/album while
    preserving full list when limit is None."""
    from deedoop import queries

    r_id = conn.execute("INSERT INTO roots(path, disk, user_path, source, created_at) "
                        "VALUES ('/mnt/disk1/P', 'disk1', '/mnt/user/P', 'share', 0)").lastrowid
    arch_id = conn.execute(
        "INSERT INTO files(root_id, dir, name, size, mtime_ns, dev, inode, nlink, ext, last_seen_run) "
        "VALUES (?, '', 'takeout-20240301T101010Z-001.zip', 5000, 0, 1, 1, 1, 'zip', 1)", (r_id,)
    ).lastrowid
    conn.execute("INSERT INTO archives(file_id, kind, takeout_set, part, members, unpacked, indexed_at) "
                 "VALUES (?, 'zip', 's1', 1, 5, 500, 1)", (arch_id,))
    for i in range(5):
        album = "Trip" if i < 3 else "Home"
        mid = conn.execute(
            "INSERT INTO files(root_id, dir, name, container_id, size, mtime_ns, dev, inode, nlink, ext, last_seen_run) "
            "VALUES (?, ?, ?, ?, 100, 0, 0, 0, 1, 'jpg', 1)",
            (r_id, f"Takeout/Google Photos/{album}", f"img_{i}.jpg", arch_id),
        ).lastrowid
        conn.execute("INSERT INTO hashes(file_id, kind, value) VALUES (?, 'blake3', ?)",
                     (mid, f"h{i}".encode().ljust(32, b"\0")))
    parts = queries.archive_parts(conn, arch_id)
    full = queries.archive_members(conn, parts)
    assert len(full) == 5
    page1 = queries.archive_members(conn, parts, limit=2, offset=0, status="new", album="Trip")
    page2 = queries.archive_members(conn, parts, limit=2, offset=2, status="new", album="Trip")
    assert [m["name"] for m in page1] == ["img_0.jpg", "img_1.jpg"]
    assert [m["name"] for m in page2] == ["img_2.jpg"]
    counts, albums, new_bytes = queries.archive_summary(conn, parts)
    assert counts["new"] == 5 and new_bytes == 500
    assert {a["name"]: a["members"] for a in albums} == {"Trip": 3, "Home": 2}


def test_read_member_bytes_rejects_spoofed_zip_header_size(tmp_path, monkeypatch):
    """M1/SC4: a zip entry whose header lies about its uncompressed size must
    never decompress unbounded bytes; read_member_bytes reads at most limit + 1."""
    import struct

    from deedoop.archives import read_member_bytes
    from deedoop.imaging import NotAnImage

    payload = b"A" * 2048
    raw = bytearray(make_zip({"big.txt": payload}))
    # Patch local file header (PK\x03\x04) uncompressed size (offset +22, 4 bytes)
    lh = raw.index(b"PK\x03\x04")
    struct.pack_into("<I", raw, lh + 22, 10)
    # Patch central directory header (PK\x01\x02) uncompressed size (offset +24, 4 bytes)
    cd = raw.index(b"PK\x01\x02")
    struct.pack_into("<I", raw, cd + 24, 10)

    p = tmp_path / "spoofed.zip"
    p.write_bytes(bytes(raw))
    with pytest.raises((NotAnImage, zipfile.BadZipFile)):
        read_member_bytes(str(p), "big.txt", limit=100)

    # Even if a decompressed stream yields > limit bytes despite small header file_size,
    # read_member_bytes caps its read to limit + 1 and raises NotAnImage("too large to preview").
    ok_zip = tmp_path / "ok.zip"
    ok_zip.write_bytes(make_zip({"big.txt": b"A" * 2048}))
    real_getinfo = zipfile.ZipFile.getinfo
    real_open = zipfile.ZipFile.open
    read_sizes: list[int] = []

    def spoofed_getinfo(self, name):
        info = real_getinfo(self, name)
        info.file_size = 10
        return info

    class SpyStream:
        def __init__(self, inner):
            self._inner = inner

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return self._inner.__exit__(*a)

        def read(self, n=-1):
            read_sizes.append(n)
            return b"A" * (n if n >= 0 else 2048)

    monkeypatch.setattr(zipfile.ZipFile, "getinfo", spoofed_getinfo)
    monkeypatch.setattr(zipfile.ZipFile, "open", lambda self, info, *a, **k: SpyStream(real_open(self, info, *a, **k)))
    with pytest.raises(NotAnImage, match="too large to preview"):
        read_member_bytes(str(ok_zip), "big.txt", limit=100)
    assert read_sizes == [101]
