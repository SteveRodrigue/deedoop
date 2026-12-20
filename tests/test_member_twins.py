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
