"""Each archive's contents are read once: two archive files with the same bytes
share one read, and a big archive a scan stopped partway through is carried on
from where it stopped, not read again from the start."""

import os

import pytest

from deedoop import archive_index, db, hashing
from deedoop.archive_index import PARTWAY, live_coverage
from deedoop.control import Stopped
from tests.conftest import scan, write
from tests.test_archives import make_tgz, make_zip, sidecar
from tests.test_images import jpeg, photo

SETTINGS = {"shares": ["Photos"], "archives_everywhere": True}


def _takeout_zip() -> bytes:
    return make_zip({
        "Takeout/Google Photos/a.jpg": jpeg(photo(3)),
        "Takeout/Google Photos/a.jpg.json": sidecar("a.jpg"),
        "Takeout/Google Photos/b.jpg": jpeg(photo(4)),
        "Takeout/notes.txt": b"some notes",
        "Takeout/inner.zip": make_zip({"deep/c.txt": b"inside an inside"}),
    })


def _opens(monkeypatch) -> list[tuple[str, int]]:
    real, opened = archive_index.stream_archive, []

    def spy(path, *a, **k):
        opened.append((os.path.basename(path), k.get("skip", 0)))
        return real(path, *a, **k)

    monkeypatch.setattr(archive_index, "stream_archive", spy)
    return opened


def _contents(conn, name: str) -> list[tuple]:
    top = conn.execute("SELECT id FROM files WHERE name = ? AND container_id = 0", (name,)).fetchone()[0]
    return _contents_of(conn, top)


def _archive(conn, name: str):
    return conn.execute("SELECT a.* FROM archives a JOIN files f ON f.id = a.file_id WHERE f.name = ?",
                        (name,)).fetchone()


# -- the same archive twice --------------------------------------------------------


def test_a_second_copy_of_an_archive_is_not_opened(unraid, conn, monkeypatch):
    data = _takeout_zip()
    write(unraid.mnt / "disk1/Photos/takeout-20240101T000000Z-001.zip", data)
    write(unraid.mnt / "disk1/Photos/Backup/takeout-20240101T000000Z-001.zip", data)
    db.set_settings(conn, SETTINGS)
    opened = _opens(monkeypatch)
    scan(unraid)
    assert len(opened) == 1  # one read for both
    rows = conn.execute("SELECT a.*, f.dir FROM archives a JOIN files f ON f.id = a.file_id ORDER BY f.dir").fetchall()
    assert len(rows) == 2
    first, second = rows
    for col in ("kind", "part", "members", "unpacked", "error", "version", "unstored", "resume_at",
                "media_members", "cov_exact", "cov_archive", "cov_new"):
        assert first[col] == second[col], col
    assert second["takeout_set"].lower().endswith("backup/takeout-20240101t000000z")  # its own Takeout, in its folder
    by_dir = {r["dir"]: r["file_id"] for r in rows}
    copies = [_contents_of(conn, fid) for fid in by_dir.values()]
    assert copies[0] == copies[1] and len(copies[0]) == 6  # 5 files and the one inside inner.zip
    # the members are each others' copies, as when both were read
    assert rows[0]["cov_archive"] == rows[0]["media_members"]
    # the archive's own hashes were taken once and saved: no second read for the exact copies
    for fid in by_dir.values():
        kinds = {r[0] for r in conn.execute("SELECT kind FROM hashes WHERE file_id = ?", (fid,))}
        assert {"partial", "blake3"} <= kinds
    opened.clear()
    scan(unraid)
    assert opened == []


def _contents_of(conn, file_id: int) -> list[tuple]:
    """Everything the index holds about an archive's members, by path."""
    out = []

    def walk(container: int, prefix: str) -> None:
        for r in conn.execute("SELECT id, dir, name, size, mtime_ns, error FROM files WHERE container_id = ? "
                              "AND container_id != 0 ORDER BY id", (container,)):
            path = f"{prefix}{r['dir']}/{r['name']}"
            hashes = sorted(tuple(h) for h in conn.execute("SELECT kind, value FROM hashes WHERE file_id = ?",
                                                           (r["id"],)))
            media = conn.execute("SELECT mime, taken_at, width, height, error FROM media WHERE file_id = ?",
                                 (r["id"],)).fetchone()
            side = conn.execute("SELECT title, taken_at FROM sidecar_json WHERE file_id = ?", (r["id"],)).fetchone()
            out.append((path, r["size"], r["mtime_ns"], r["error"], hashes, media and tuple(media),
                        side and tuple(side)))
            walk(r["id"], path + "!")

    walk(file_id, "")
    return out


def test_a_copy_matches_a_fresh_read_exactly(unraid, conn, monkeypatch):
    data = _takeout_zip()
    write(unraid.mnt / "disk1/Photos/a.zip", data)
    write(unraid.mnt / "disk2/Photos/b.zip", data)
    db.set_settings(conn, SETTINGS)
    scan(unraid)
    copied = _contents(conn, "b.zip") if _archive(conn, "b.zip") else None
    # read b.zip on its own, as before this change, and compare
    monkeypatch.setattr(archive_index, "find_same", lambda *a, **k: None)
    conn.execute("DELETE FROM archives")
    scan(unraid)
    assert copied is not None and _contents(conn, "b.zip") == copied
    assert _contents(conn, "a.zip") == copied


def test_hardlinks_are_shared_without_hashing(unraid, conn, monkeypatch):
    a = write(unraid.mnt / "disk1/Photos/a.zip", _takeout_zip())
    (unraid.mnt / "disk1/Photos/old").mkdir()
    os.link(a, unraid.mnt / "disk1/Photos/old/a.zip")
    db.set_settings(conn, SETTINGS)
    opened = _opens(monkeypatch)
    hashed = []
    real = archive_index.full_hash
    monkeypatch.setattr(archive_index, "full_hash", lambda *a, **k: hashed.append(a[0]) or real(*a, **k))
    scan(unraid)
    assert len(opened) == 1 and hashed == []
    assert conn.execute("SELECT COUNT(*) FROM archives WHERE error IS NULL").fetchone()[0] == 2


def test_same_size_other_bytes_are_both_read(unraid, conn, monkeypatch):
    one = make_zip({"x.txt": b"aaaa"})
    two = make_zip({"x.txt": b"bbbb"})
    assert len(one) == len(two)
    write(unraid.mnt / "disk1/Photos/one.zip", one)
    write(unraid.mnt / "disk1/Photos/two.zip", two)
    db.set_settings(conn, SETTINGS)
    opened = _opens(monkeypatch)
    scan(unraid)
    assert sorted(n for n, _ in opened) == ["one.zip", "two.zip"]
    values = {r[0] for r in conn.execute(
        "SELECT h.value FROM hashes h JOIN files f ON f.id = h.file_id WHERE f.container_id != 0 AND h.kind = 'blake3'")}
    assert len(values) == 2


def test_an_archive_that_failed_is_not_copied(unraid, conn, monkeypatch):
    data = _takeout_zip()
    write(unraid.mnt / "disk1/Photos/a.zip", data)
    db.set_settings(conn, SETTINGS)
    scan(unraid)
    conn.execute("UPDATE archives SET error = 'Could not read'")  # a's read is not to be trusted
    write(unraid.mnt / "disk2/Photos/b.zip", data)
    opened = _opens(monkeypatch)
    scan(unraid)
    assert ("b.zip", 0) in opened


# -- carrying on after a stop ------------------------------------------------------


def _many(n: int) -> dict[str, bytes]:
    return {f"Takeout/f{i:03}.txt": f"file number {i}".encode() * 50 for i in range(n)}


def _stop_after(monkeypatch, k: int) -> list[tuple[str, int]]:
    """stream_archive raises Stopped after handing out k members, as a Stop
    button or the end of the schedule window would."""
    real, calls = archive_index.stream_archive, []

    def stopping(path, *a, **kw):
        calls.append((os.path.basename(path), kw.get("skip", 0)))
        for i, m in enumerate(real(path, *a, **kw)):
            if i == k:
                raise Stopped("stopped by the test")
            yield m

    monkeypatch.setattr(archive_index, "stream_archive", stopping)
    return calls


@pytest.mark.parametrize("kind", ["zip", "tgz"])
def test_a_stopped_read_carries_on_where_it_stopped(unraid, conn, monkeypatch, kind):
    entries = _many(30)
    name = f"big.{kind}"
    write(unraid.mnt / f"disk1/Photos/{name}", make_zip(entries) if kind == "zip" else make_tgz(entries))
    db.set_settings(conn, SETTINGS)
    monkeypatch.setattr(archive_index, "SAVE_EVERY", 0.0)  # save after every member
    _stop_after(monkeypatch, 12)
    with pytest.raises(Stopped):
        scan(unraid)
    a = _archive(conn, name)
    assert a["resume_at"] == 12 and a["error"] == PARTWAY and a["members"] == 12
    fid = a["file_id"]
    # Half read is never 100%: no page and no removal treats it as covered
    assert live_coverage(conn, fid, None)["error"] and live_coverage(conn, fid, None)["level"] is None

    monkeypatch.undo()
    hashed = []
    real_finish = archive_index.ArchiveSaver.add
    monkeypatch.setattr(archive_index.ArchiveSaver, "add", lambda self, m: hashed.append(m.path) or real_finish(self, m))
    opened = _opens(monkeypatch)
    scan(unraid)
    assert opened == [(name, 12)]
    assert hashed == sorted(entries)[12:]  # only the rest was read
    a = _archive(conn, name)
    assert a["resume_at"] is None and a["error"] is None and a["members"] == 30 and a["unstored"] == 0
    names = [r[0] for r in conn.execute("SELECT name FROM files WHERE container_id = ? AND container_id != 0 "
                                        "ORDER BY name", (fid,))]
    assert names == [p.rpartition("/")[2] for p in sorted(entries)]
    opened.clear()
    scan(unraid)
    assert opened == []


def test_a_resumed_read_matches_a_read_in_one_go(unraid, conn, monkeypatch):
    data = _takeout_zip()
    write(unraid.mnt / "disk1/Photos/a.zip", data)
    db.set_settings(conn, SETTINGS)
    monkeypatch.setattr(archive_index, "SAVE_EVERY", 0.0)
    _stop_after(monkeypatch, 2)
    with pytest.raises(Stopped):
        scan(unraid)
    monkeypatch.undo()
    scan(unraid)
    resumed = _contents(conn, "a.zip")
    row = dict(_archive(conn, "a.zip"))
    conn.execute("DELETE FROM archives")
    conn.execute("UPDATE jobs SET progress = '{}'")  # the next scan looks at every file (dirty.py)
    scan(unraid)
    assert _contents(conn, "a.zip") == resumed
    fresh = dict(_archive(conn, "a.zip"))
    for col in ("members", "unpacked", "unstored", "takeout_set", "error", "resume_at", "cov_new"):
        assert row[col] == fresh[col], col


def test_a_stop_saves_what_was_read_since_the_last_save(unraid, conn, monkeypatch):
    write(unraid.mnt / "disk1/Photos/big.zip", make_zip(_many(10)))
    db.set_settings(conn, SETTINGS)
    # no save is due (an hour), but a stop keeps what was read
    monkeypatch.setattr(archive_index, "SAVE_EVERY", 3600.0)
    _stop_after(monkeypatch, 4)
    with pytest.raises(Stopped):
        scan(unraid)
    assert _archive(conn, "big.zip")["resume_at"] == 4


def test_repeated_paths_are_counted_once_across_a_stop(unraid, conn, monkeypatch):
    # an appended tar: the same path twice. The second copy is left out and
    # counted (issue #65), whether or not the read stopped in between.
    import io
    import tarfile

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for i, (n, d) in enumerate([("a.txt", b"one"), ("b.txt", b"two"), ("a.txt", b"newer"), ("c.txt", b"x")]):
            ti = tarfile.TarInfo(n)
            ti.size, ti.mtime = len(d), 1_700_000_000 + i
            tf.addfile(ti, io.BytesIO(d))
    write(unraid.mnt / "disk1/Photos/app.tgz", buf.getvalue())
    db.set_settings(conn, SETTINGS)
    monkeypatch.setattr(archive_index, "SAVE_EVERY", 0.0)
    _stop_after(monkeypatch, 3)  # stops after the repeated a.txt
    with pytest.raises(Stopped):
        scan(unraid)
    assert _archive(conn, "app.tgz")["unstored"] == 1
    monkeypatch.undo()
    scan(unraid)
    a = _archive(conn, "app.tgz")
    assert (a["members"], a["unstored"], a["resume_at"], a["error"]) == (4, 1, None, None)  # as a read in one go counts them


def test_a_partly_read_archive_that_changed_is_read_from_the_start(unraid, conn, monkeypatch):
    z = write(unraid.mnt / "disk1/Photos/big.zip", make_zip(_many(10)))
    db.set_settings(conn, SETTINGS)
    monkeypatch.setattr(archive_index, "SAVE_EVERY", 0.0)
    _stop_after(monkeypatch, 4)
    with pytest.raises(Stopped):
        scan(unraid)
    monkeypatch.undo()
    write(z, make_zip(_many(6)))
    opened = _opens(monkeypatch)
    scan(unraid)
    assert opened == [("big.zip", 0)]
    a = _archive(conn, "big.zip")
    assert (a["members"], a["resume_at"], a["error"]) == (6, None, None)


def test_a_read_that_fails_after_saving_partway_keeps_nothing(unraid, conn, monkeypatch):
    write(unraid.mnt / "disk1/Photos/big.zip", make_zip(_many(10)))
    db.set_settings(conn, SETTINGS)
    monkeypatch.setattr(archive_index, "SAVE_EVERY", 0.0)
    real = archive_index.stream_archive

    def broken(path, *a, **kw):
        for i, m in enumerate(real(path, *a, **kw)):
            if i == 5:
                raise OSError("Input/output error")
            yield m

    monkeypatch.setattr(archive_index, "stream_archive", broken)
    scan(unraid)
    a = _archive(conn, "big.zip")
    assert a["members"] == 0 and "Input/output error" in a["error"] and a["resume_at"] is None
    assert conn.execute("SELECT COUNT(*) FROM files WHERE container_id = ? AND container_id != 0",
                        (a["file_id"],)).fetchone()[0] == 0


def test_hash_phase_keeps_the_archive_hashes(unraid, conn, monkeypatch):
    # the twin check's hashes are the exact-copy phases' own: not taken twice
    data = _takeout_zip()
    write(unraid.mnt / "disk1/Photos/a.zip", data)
    write(unraid.mnt / "disk2/Photos/b.zip", data)
    db.set_settings(conn, SETTINGS)
    calls = []
    real = hashing.full_hash
    monkeypatch.setattr(archive_index, "full_hash", lambda p, *a, **k: calls.append(p) or real(p, *a, **k))
    from deedoop import engine
    monkeypatch.setattr(engine, "full_hash", lambda p, *a, **k: calls.append(p) or real(p, *a, **k))
    scan(unraid)
    assert sorted(os.path.basename(p) for p in calls) == ["a.zip", "b.zip"]
    groups = conn.execute("SELECT COUNT(*) FROM groups").fetchone()[0]
    assert groups >= 1


def test_looking_for_a_twin_never_reads_the_whole_files_table(unraid, conn, monkeypatch):
    # A large index holds ~2 million files on an array disk: the twin lookup and
    # the copy start from the few archives and the members index (no SCAN files)
    write(unraid.mnt / "disk1/Photos/a.zip", _takeout_zip())
    write(unraid.mnt / "disk2/Photos/b.zip", _takeout_zip())
    db.set_settings(conn, SETTINGS)
    plans = []
    real = db.connect

    def tracing(*a, **k):
        c = real(*a, **k)

        def trace(sql):
            s = sql.lstrip().upper()
            if s.startswith("SELECT") and ("ARCHIVES A CROSS JOIN" in s or "CONTAINER_ID IN (" in s):
                plans.append((sql, [r[3] for r in c.execute("EXPLAIN QUERY PLAN " + sql)] if "?" not in sql else None))

        c.set_trace_callback(trace)
        return c

    monkeypatch.setattr(archive_index.db, "connect", tracing)
    scan(unraid)
    assert _archive(conn, "b.zip")["members"] == _archive(conn, "a.zip")["members"]
    # the statements, as run, with their values filled in by SQLite's trace
    checked = [p for _, p in plans if p is not None]
    assert checked and not any(step.startswith("SCAN f") or step == "SCAN files" for p in checked for step in p), plans


# -- moved or renamed outside deedoop ---------------------------------------------


def _ids(conn, name: str) -> list[int]:
    top = conn.execute("SELECT id FROM files WHERE name = ? AND container_id = 0", (name,)).fetchone()[0]
    return [r[0] for r in conn.execute("SELECT id FROM files WHERE container_id = ? AND container_id != 0 ORDER BY id",
                                       (top,))]


def _no_full_hash(monkeypatch) -> list[str]:
    calls = []
    real = archive_index.full_hash
    monkeypatch.setattr(archive_index, "full_hash", lambda p, *a, **k: calls.append(p) or real(p, *a, **k))
    return calls


def test_a_renamed_archive_keeps_its_contents(unraid, conn, monkeypatch):
    old = write(unraid.mnt / "disk1/Photos/takeout-20240101T000000Z-001.zip", _takeout_zip())
    db.set_settings(conn, SETTINGS)
    scan(unraid)
    before = _contents(conn, old.name)
    ids = _ids(conn, old.name)
    (unraid.mnt / "disk1/Photos/2024").mkdir()
    new = unraid.mnt / "disk1/Photos/2024/takeout-20240101T000000Z-001.zip"
    os.rename(old, new)
    opened, hashed = _opens(monkeypatch), _no_full_hash(monkeypatch)
    scan(unraid)
    assert opened == [] and hashed == []
    assert _contents(conn, new.name) == before and _ids(conn, new.name) == ids  # the same rows, moved
    rows = conn.execute("SELECT a.*, f.dir FROM archives a JOIN files f ON f.id = a.file_id").fetchall()
    assert len(rows) == 1 and rows[0]["dir"] == "2024" and rows[0]["takeout_set"].lower().endswith(
        "2024/takeout-20240101t000000z")
    assert conn.execute("SELECT COUNT(*) FROM files WHERE state != 'present'").fetchone()[0] == 0
    assert rows[0]["media_members"] and rows[0]["cov_new"] == rows[0]["media_members"]  # coverage worked out again


def test_an_archive_moved_to_another_disk_is_known_by_its_signature(unraid, conn, monkeypatch):
    old = write(unraid.mnt / "disk1/Photos/a.zip", _takeout_zip())
    db.set_settings(conn, SETTINGS)
    scan(unraid)
    assert conn.execute("SELECT COUNT(*) FROM hashes WHERE kind = 'zip_sig'").fetchone()[0] == 1  # taken with the read
    before = _contents(conn, "a.zip")
    data = old.read_bytes()
    st = old.stat()
    old.unlink()
    write(unraid.mnt / "disk2/Photos/moved/a.zip", data, mtime=st.st_mtime)  # a copy, then a delete: a new inode
    opened, hashed = _opens(monkeypatch), _no_full_hash(monkeypatch)
    log = _log(unraid)
    assert opened == [] and hashed == []
    assert _contents(conn, "a.zip") == before
    assert any("moved here from" in m for m in log)
    assert conn.execute("SELECT COUNT(*) FROM archives").fetchone()[0] == 1


def test_a_moved_tar_is_known_by_the_hash_taken_while_it_was_read(unraid, conn, monkeypatch):
    old = write(unraid.mnt / "disk1/Photos/takeout-20240101T000000Z-001.tgz",
                make_tgz({"Takeout/x.txt": b"hello" * 100, "Takeout/y.txt": b"world"}))
    db.set_settings(conn, SETTINGS)
    scan(unraid)
    fid = conn.execute("SELECT file_id FROM archives").fetchone()[0]
    import blake3
    assert conn.execute("SELECT value FROM hashes WHERE file_id = ? AND kind = 'blake3'", (fid,)).fetchone()[0] == \
        blake3.blake3(old.read_bytes()).digest()  # the archive's own hash came with its read
    data = old.read_bytes()
    old.unlink()
    write(unraid.mnt / "disk2/Photos/takeout-20240101T000000Z-001.tgz", data)
    opened = _opens(monkeypatch)
    scan(unraid)
    assert opened == []
    assert conn.execute("SELECT members FROM archives").fetchone()[0] == 2


def test_zips_read_before_signatures_get_one_without_a_read(unraid, conn, monkeypatch):
    old = write(unraid.mnt / "disk1/Photos/a.zip", _takeout_zip())
    db.set_settings(conn, SETTINGS)
    scan(unraid)
    conn.execute("DELETE FROM hashes WHERE kind IN ('zip_sig', 'partial') AND file_id IN (SELECT file_id FROM archives)")
    opened = _opens(monkeypatch)
    scan(unraid)  # as on the first scan after an update
    assert opened == []
    assert conn.execute("SELECT COUNT(*) FROM hashes WHERE kind IN ('zip_sig', 'partial') "
                        "AND file_id IN (SELECT file_id FROM archives)").fetchone()[0] == 2
    data = old.read_bytes()
    old.unlink()
    write(unraid.mnt / "disk2/Photos/a.zip", data)
    scan(unraid)
    assert opened == []


def test_a_gone_archive_with_nothing_to_compare_is_read_again(unraid, conn, monkeypatch):
    # a gone archive whose bytes were never hashed whole and that is not the same
    # file on the same disk cannot be told apart from another: read the new one
    old = write(unraid.mnt / "disk1/Photos/a.zip", _takeout_zip())
    db.set_settings(conn, SETTINGS)
    scan(unraid)
    conn.execute("DELETE FROM hashes WHERE file_id IN (SELECT file_id FROM archives)")
    data = old.read_bytes()
    old.unlink()
    write(unraid.mnt / "disk2/Photos/a.zip", data)
    opened = _opens(monkeypatch)
    scan(unraid)
    assert [n for n, _ in opened] == ["a.zip"]
    assert conn.execute("SELECT COUNT(*) FROM archives").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM files WHERE state != 'present'").fetchone()[0] == 0


def test_same_size_other_bytes_is_not_a_move(unraid, conn, monkeypatch):
    # photos are read even when no other file has their size (archives.may_defer)
    one = write(unraid.mnt / "disk1/Photos/one.zip", make_zip({"x.jpg": b"aaaa"}))
    db.set_settings(conn, SETTINGS)
    scan(unraid)
    one.unlink()
    write(unraid.mnt / "disk2/Photos/one.zip", make_zip({"x.jpg": b"bbbb"}))
    opened = _opens(monkeypatch)
    scan(unraid)
    assert [n for n, _ in opened] == ["one.zip"]
    value = conn.execute("SELECT h.value FROM hashes h JOIN files f ON f.id = h.file_id "
                         "WHERE f.container_id != 0 AND h.kind = 'blake3'").fetchall()
    import blake3
    assert [v[0] for v in value] == [blake3.blake3(b"bbbb").digest()]


def test_a_deleted_archive_leaves_the_index_by_the_end_of_the_scan(unraid, conn):
    old = write(unraid.mnt / "disk1/Photos/a.zip", _takeout_zip())
    write(unraid.mnt / "disk1/Photos/Takeout/b.txt", b"some notes")  # a loose copy of a member
    db.set_settings(conn, SETTINGS)
    scan(unraid)
    old.unlink()
    log = _log(unraid)
    assert conn.execute("SELECT COUNT(*) FROM archives").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM files WHERE container_id != 0").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM files WHERE state != 'present'").fetchone()[0] == 0
    assert any("1 archive no longer on disk dropped" in m for m in log)
    # no duplicate group holds a member of the archive that is gone
    assert conn.execute("SELECT COUNT(*) FROM group_members gm JOIN files f ON f.id = gm.file_id "
                        "WHERE f.container_id != 0").fetchone()[0] == 0


def test_two_disks_never_read_two_copies_at_once(unraid, conn, monkeypatch):
    import time

    data = _takeout_zip()
    write(unraid.mnt / "disk1/Photos/a.zip", data)
    write(unraid.mnt / "disk2/Photos/b.zip", data)
    db.set_settings(conn, {**SETTINGS, "disk_mode": "parallel", "parallel_disks": 2})
    real, opened = archive_index.stream_archive, []

    def slow(path, *a, **k):
        opened.append(os.path.basename(path))
        for m in real(path, *a, **k):
            time.sleep(0.2)  # long enough for the other disk to reach its copy
            yield m

    monkeypatch.setattr(archive_index, "stream_archive", slow)
    log = _log(unraid)
    assert len(opened) == 1
    assert any("waiting for" in m for m in log)  # the second disk waited for the first
    assert _contents(conn, "a.zip") == _contents(conn, "b.zip")


def _log(cfg) -> list[str]:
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
