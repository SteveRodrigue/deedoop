"""Members of a zip whose size no other file has are listed from the zip's table
of contents and not unzipped (2026-12-20): they cannot be a copy of anything
yet. The full-hash step reads them from the zip once a file of that size turns
up. Photos, JSON and archives inside are always read."""

import io
import os
import zipfile

from deedoop import archives, db, engine
from deedoop.hashing import Expected
from tests.conftest import scan, write
from tests.test_archives import make_zip


def _cov(conn, name="old.zip"):
    return tuple(conn.execute(
        "SELECT a.cov_exact, a.cov_archive, a.cov_new FROM archives a JOIN files f ON f.id = a.file_id "
        "WHERE f.name = ?", (name,)).fetchone())


def _b3(conn, name, container=True):
    op = "!=" if container else "="
    return [r[0] for r in conn.execute(
        f"SELECT h.value FROM files f LEFT JOIN hashes h ON h.file_id = f.id AND h.kind = 'blake3' "  # noqa: S608
        f"WHERE f.name = ? AND f.container_id {op} 0 ORDER BY f.id", (name,))]


def _setup(conn):
    db.set_settings(conn, {"shares": ["Photos"], "archives_everywhere": True})


def test_a_member_of_a_size_nothing_else_has_is_listed_not_read(unraid, conn, monkeypatch):
    write(unraid.mnt / "disk2/Photos/old.zip", make_zip({"report.docx": os.urandom(300_000),
                                                         "pic.jpg": b"not really a photo"}))
    _setup(conn)
    scan(unraid)
    assert _b3(conn, "report.docx") == [None]  # listed, not unzipped
    assert _b3(conn, "pic.jpg")[0] is not None  # photos are always read
    assert _cov(conn) == (0, 0, 2)  # new, not "could not be read"
    row = conn.execute("SELECT error, size FROM files WHERE name = 'report.docx'").fetchone()
    assert row["error"] is None and row["size"] == 300_000


def test_it_is_read_when_the_same_file_turns_up_on_disk(unraid, conn):
    data = os.urandom(300_000)
    write(unraid.mnt / "disk2/Photos/old.zip", make_zip({"report.docx": data}))
    _setup(conn)
    scan(unraid)
    write(unraid.mnt / "disk1/Photos/report.docx", data)
    scan(unraid)
    assert _b3(conn, "report.docx") == _b3(conn, "report.docx", container=False)
    assert _cov(conn) == (1, 0, 0)


def test_a_small_file_turning_up_works_too(unraid, conn):
    data = os.urandom(5_000)
    write(unraid.mnt / "disk2/Photos/old.zip", make_zip({"notes.txt": data}))
    _setup(conn)
    scan(unraid)
    assert _b3(conn, "notes.txt") == [None]
    write(unraid.mnt / "disk1/Photos/n.txt", data)
    scan(unraid)
    assert _cov(conn) == (1, 0, 0)


def test_a_file_of_the_same_size_with_other_bytes_leaves_it_new(unraid, conn):
    write(unraid.mnt / "disk2/Photos/old.zip", make_zip({"report.docx": os.urandom(300_000)}))
    _setup(conn)
    scan(unraid)
    write(unraid.mnt / "disk1/Photos/other.docx", os.urandom(300_000))
    scan(unraid)
    assert _b3(conn, "report.docx")[0] is not None  # read, since a size twin turned up
    assert _cov(conn) == (0, 0, 1)


def test_a_copy_already_on_disk_is_read_at_once(unraid, conn):
    data = os.urandom(300_000)
    write(unraid.mnt / "disk1/Photos/report.docx", data)
    write(unraid.mnt / "disk2/Photos/old.zip", make_zip({"report.docx": data}))
    _setup(conn)
    scan(unraid)
    assert _cov(conn) == (1, 0, 0)


def test_the_same_file_in_two_zips_is_found(unraid, conn):
    """Both zips may be read before either is saved (two disks at once): each
    lists the file, and the full-hash step reads both."""
    data = os.urandom(300_000)
    write(unraid.mnt / "disk1/Photos/a.zip", make_zip({"report.docx": data, "x.bin": os.urandom(1000)}))
    write(unraid.mnt / "disk2/Photos/old.zip", make_zip({"report.docx": data}))
    _setup(conn)
    scan(unraid)
    b3 = _b3(conn, "report.docx")
    assert b3[0] is not None and b3[0] == b3[1]
    assert _cov(conn) == (0, 1, 0)


def test_a_copy_of_the_zip_reads_its_files_once(unraid, conn, monkeypatch):
    """A zip with the same bytes takes its files from the first (copy_twin):
    the files waiting in both share a size, so they are read, once, and the
    hash goes to both."""
    blob = make_zip({"report.docx": os.urandom(300_000), "b.bin": os.urandom(200_000)})
    write(unraid.mnt / "disk2/Photos/old.zip", blob)
    _setup(conn)
    scan(unraid)
    assert _b3(conn, "report.docx") == [None]
    write(unraid.mnt / "disk2/Photos/copy/old.zip", blob)
    calls = []
    real = engine.hash_members
    monkeypatch.setattr(engine, "hash_members", lambda path, *a, **k: calls.append(path) or real(path, *a, **k))
    scan(unraid)
    b3 = _b3(conn, "report.docx")
    assert len(b3) == 2 and b3[0] is not None and b3[0] == b3[1]
    assert len(calls) == 1


def test_a_zip_with_a_path_twice_is_read_whole(unraid, conn):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z, __import__("warnings").catch_warnings():
        __import__("warnings").simplefilter("ignore")
        z.writestr("a.bin", os.urandom(1000))
        z.writestr("a.bin", os.urandom(2000))
        z.writestr("b.bin", os.urandom(3000))
    write(unraid.mnt / "disk2/Photos/old.zip", buf.getvalue())
    _setup(conn)
    scan(unraid)
    assert _b3(conn, "b.bin")[0] is not None


def test_an_unchanged_rescan_reads_no_waiting_member(unraid, conn, monkeypatch):
    write(unraid.mnt / "disk2/Photos/old.zip", make_zip({"report.docx": os.urandom(300_000)}))
    _setup(conn)
    scan(unraid)
    calls = []
    monkeypatch.setattr(engine, "hash_members", lambda *a, **k: calls.append(a) or {})
    scan(unraid)
    assert calls == []
    assert _b3(conn, "report.docx") == [None]


def test_hash_members_checks_the_size_the_table_of_contents_claims(tmp_path):
    """SC4: a member's size comes from the zip's table of contents. A member
    that holds other than it said gets an error, never a hash."""
    data = os.urandom(10_000)
    p = write(tmp_path / "a.zip", make_zip({"d/a.bin": data, "b.bin": b"x"}))
    st = p.stat()
    got = archives.hash_members(str(p), Expected(st.st_size, st.st_mtime_ns),
                                {"d/a.bin": 10_000, "b.bin": 5, "gone.bin": 3})
    import blake3
    assert got["d/a.bin"] == blake3.blake3(data).digest()
    assert isinstance(got["b.bin"], str) and "not the 5" in got["b.bin"]
    assert got["gone.bin"] == "no longer inside the archive"


def test_the_search_for_waiting_members_never_seeks_file_by_file(tmp_path):
    """A rescan looks through the touched files' sizes in the size index; a scan
    that looks at everything reads the files table once, in order, not a seek
    for each of the millions of files with a shared size."""
    from deedoop import dirty

    db.init(tmp_path / "i.db")
    c = db.connect(tmp_path / "i.db")
    for since, want, never in ((5, "SEARCH m USING INDEX files_size", "SCAN m"),
                               (None, "SCAN m", "SEARCH m USING INDEX files_size")):
        dirty.set_since(c, since)
        plan: list[str] = []
        real = c.execute

        class Spy:
            def execute(self, sql, args=(), real=real, plan=plan):
                plan.extend(r[3] for r in real("EXPLAIN QUERY PLAN " + sql, args).fetchall())
                return real(sql, args)
        spy = Spy()
        spy.since = since  # type: ignore[attr-defined]
        engine._with_waiting_members(spy, [], None)  # type: ignore[arg-type]
        assert any(want in p for p in plan), plan
        assert not any(p.strip() == never or p.startswith(never) for p in plan), plan
