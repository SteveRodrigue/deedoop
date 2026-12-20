"""A big file on disk whose only copy of the same size is inside an archive
(2026-12-20). Since 0.47 members keep their BLAKE3 and no quick hash, so no
quick hash was ever shared and the file on disk never got its full hash: a
video on disk and in a Takeout showed as "not on disk yet", and the archive
never reached 100%."""

import os

from deedoop import db
from tests.conftest import scan, write
from tests.test_archives import make_zip


def _cov(conn):
    return tuple(conn.execute("SELECT cov_exact, cov_new FROM archives").fetchone())


def test_a_big_file_inside_an_archive_is_found_on_disk(unraid, conn):
    m = unraid.mnt
    data = os.urandom(400_000)
    write(m / "disk1/Photos/clip.bin", data)
    write(m / "disk2/Photos/old.zip", make_zip({"clip.bin": data}))
    db.set_settings(conn, {"shares": ["Photos"], "archives_everywhere": True})
    scan(unraid)
    assert _cov(conn) == (1, 0)


def test_a_rescan_finds_it_from_a_new_archive(unraid, conn):
    """The file on disk was hashed quickly by an earlier scan (its size twin was
    another file, since gone); the archive comes later."""
    m = unraid.mnt
    data = os.urandom(400_000)
    write(m / "disk1/Photos/clip.bin", data)
    db.set_settings(conn, {"shares": ["Photos"], "archives_everywhere": True})
    scan(unraid)
    write(m / "disk2/Photos/old.zip", make_zip({"clip.bin": data}))
    scan(unraid)
    assert _cov(conn) == (1, 0)


def test_a_rescan_finds_it_from_a_new_file_on_disk(unraid, conn):
    m = unraid.mnt
    data = os.urandom(400_000)
    write(m / "disk2/Photos/old.zip", make_zip({"clip.bin": data}))
    db.set_settings(conn, {"shares": ["Photos"], "archives_everywhere": True})
    scan(unraid)
    assert _cov(conn) == (0, 1)
    write(m / "disk1/Photos/clip.bin", data)
    scan(unraid)
    assert _cov(conn) == (1, 0)


def test_a_file_of_the_same_size_but_other_bytes_stays_new(unraid, conn):
    m = unraid.mnt
    write(m / "disk1/Photos/clip.bin", os.urandom(400_000))
    write(m / "disk2/Photos/old.zip", make_zip({"clip.bin": os.urandom(400_000)}))
    db.set_settings(conn, {"shares": ["Photos"], "archives_everywhere": True})
    scan(unraid)
    assert _cov(conn) == (0, 1)


def test_files_hashed_before_the_fix_are_checked_once(unraid, conn):
    """An index from before: the file on disk has only its quick hash. Nothing
    changed on disk, yet the next scan checks each disk once and finds it."""
    m = unraid.mnt
    data = os.urandom(400_000)
    write(m / "disk1/Photos/clip.bin", data)
    write(m / "disk2/Photos/old.zip", make_zip({"clip.bin": data}))
    db.set_settings(conn, {"shares": ["Photos"], "archives_everywhere": True})
    scan(unraid)
    fid = conn.execute("SELECT id FROM files WHERE name = 'clip.bin' AND container_id = 0").fetchone()[0]
    conn.execute("DELETE FROM hashes WHERE file_id = ? AND kind = 'blake3'", (fid,))
    conn.execute("UPDATE archives SET cov_exact = 0, cov_new = 1")
    db.set_settings(conn, {"member_twins_checked": []})
    scan(unraid)
    assert conn.execute("SELECT 1 FROM hashes WHERE file_id = ? AND kind = 'blake3'", (fid,)).fetchone()
    assert _cov(conn) == (1, 0)
    assert {"disk1", "*"} & set(db.get_settings(conn)["member_twins_checked"])


def test_a_disk_with_nothing_to_find_is_marked_checked(unraid, conn):
    write(unraid.mnt / "disk1/Photos/a.bin", os.urandom(400_000))
    db.set_settings(conn, {"shares": ["Photos"]})
    scan(unraid)
    scan(unraid)
    assert {"disk1", "*"} & set(db.get_settings(conn)["member_twins_checked"])


def test_the_every_disk_check_runs_only_once(unraid, conn, monkeypatch):
    """The queue looks for these files on every disk at once (disk None).
    Once each disk has had its check, an unchanged rescan does not look again."""
    from deedoop import engine

    m = unraid.mnt
    data = os.urandom(400_000)
    write(m / "disk1/Photos/clip.bin", data)
    write(m / "disk2/Photos/old.zip", make_zip({"clip.bin": data}))
    write(m / "disk2/Photos/other.bin", os.urandom(300_000))
    db.set_settings(conn, {"shares": ["Photos"], "archives_everywhere": True})
    scan(unraid)
    fid = conn.execute("SELECT id FROM files WHERE name = 'clip.bin' AND container_id = 0").fetchone()[0]
    conn.execute("DELETE FROM hashes WHERE file_id = ? AND kind = 'blake3'", (fid,))
    db.set_settings(conn, {"member_twins_checked": []})
    scan(unraid)
    assert engine._twins_done(conn, None)
    calls = []
    real = engine._with_member_twins
    monkeypatch.setattr(engine, "_with_member_twins", lambda *a: calls.append(a[3]) or real(*a))
    scan(unraid)
    assert calls == []
