"""Archives already fully on disk: the two coverage levels and their removal
through the Changes flow (quarantine, checked again just before)."""

import os
import time

import pytest

from deedoop import changes, db, queries
from deedoop.archive_index import level_of, refresh_coverage
from tests.conftest import scan, write
from tests.test_archives import make_zip, sidecar
from tests.test_changes import allow, run
from tests.test_images import jpeg, photo

GP = "Takeout/Google Photos/Trip/"


@pytest.fixture
def hoard(unraid, conn):
    """Three Takeouts on disk2 (shown with what is already on disk1):
    - takeout-…A: two parts; part 1 holds a photo and a document, both
      unzipped on disk1 byte for byte; part 2 holds only Google's JSON.
    - takeout-…B: a photo that is on disk1 only with other metadata.
    - takeout-…C: one file not on disk at all."""
    m = unraid.mnt
    pic, doc = jpeg(photo(41), exif={0x010F: "Canon"}), os.urandom(80_000)
    img = photo(42)
    write(m / "disk1/Photos/Trip/IMG_1.JPG", pic)
    write(m / "disk1/Photos/Trip/notes.pdf", doc)
    write(m / "disk1/Photos/Trip/IMG_2.JPG", jpeg(img, exif={0x010F: "Canon", 0x0132: "2019:05:05 10:00:00"}))
    t = m / "disk2/Backups/Takeout"
    write(t / "takeout-20240101T000000Z-001.zip", make_zip({GP + "IMG_1.JPG": pic, GP + "notes.pdf": doc}))
    write(t / "takeout-20240101T000000Z-002.zip", make_zip({GP + "IMG_1.JPG.json": sidecar("IMG_1.JPG")}))
    write(t / "takeout-20240202T000000Z-001.zip", make_zip({GP + "IMG_2.JPG": jpeg(img, exif={0x010F: "Canon"})}))
    write(t / "takeout-20240303T000000Z-001.zip", make_zip({GP + "new.bin": os.urandom(5000)}))
    for share in ("Photos", "Backups"):
        (m / "user" / share).mkdir(parents=True, exist_ok=True)
    db.set_settings(conn, {"shares": ["Photos", "Backups"]})
    scan(unraid)
    return m


def by_label(conn):
    return {e["label"]: e for e in queries.archive_list(conn)}


def test_level_of_rules():
    assert level_of({"exact": 3}, 3) == "exact"
    assert level_of({"exact": 2, "image": 1}, 3) == "similar"
    assert level_of({"exact": 2, "similar": 1}, 3) == "similar"
    assert level_of({"exact": 2, "archive": 1}, 3) is None  # only in another archive does not count
    assert level_of({"exact": 2, "new": 1}, 3) is None
    assert level_of({"exact": 3}, 3, errors=1) is None  # a part could not be read
    assert level_of({}, 0) is None


def test_two_levels_on_the_archives_tab(unraid, conn, hoard):
    arcs = by_label(conn)
    a, b, c = (arcs[f"takeout-2024{d}T000000Z"] for d in ("0101", "0202", "0303"))
    assert (a["level"], a["exact_pct"], a["any_pct"]) == ("exact", 100, 100)
    assert (b["level"], b["exact_pct"], b["any_pct"]) == ("similar", 0, 100)
    assert (c["level"], c["exact_pct"], c["any_pct"]) == (None, 0, 0)
    assert [p["name"] for p in changes.covered_archives(conn, "exact", None)] == [
        "takeout-20240101T000000Z-001.zip", "takeout-20240101T000000Z-002.zip"]  # the JSON-only part goes with it
    assert len(changes.covered_archives(conn, "similar", 8)) == 3  # exact ones count at the similar level too


def test_remove_exact_archive_to_quarantine_and_undo(unraid, conn, hoard):
    m = hoard
    with pytest.raises(changes.ChangeError, match="turned off"):
        changes.create_archive_removal(conn, m, "quarantine", "exact", None)
    allow(conn)
    with pytest.raises(changes.ChangeError, match="hardlinks"):
        changes.create_archive_removal(conn, m, "hardlink", "exact", None)
    aid = changes.create_archive_removal(conn, m, "quarantine", "exact", None)
    assert run(unraid, aid)["done"] == 2
    t = m / "disk2/Backups/Takeout"
    q = m / f"disk2/Backups/.deedoop-quarantine/{aid}/Takeout"
    assert not (t / "takeout-20240101T000000Z-001.zip").exists()
    assert (q / "takeout-20240101T000000Z-001.zip").exists() and (q / "takeout-20240101T000000Z-002.zip").exists()
    assert (t / "takeout-20240202T000000Z-001.zip").exists()  # 100% only with the similar level: left alone
    assert (m / "disk1/Photos/Trip/IMG_1.JPG").exists()  # the copies on disk are never touched
    assert "takeout-20240101T000000Z" not in by_label(conn)
    # its members no longer count as copies of anything
    assert conn.execute("SELECT COUNT(*) FROM files WHERE container_id != 0 AND state = 'present' AND name = 'notes.pdf'"
                        ).fetchone()[0] == 0

    assert run(unraid, aid, changes.run_undo) == {"undone": 2, "failed": 0}
    assert (t / "takeout-20240101T000000Z-001.zip").exists()
    assert by_label(conn)["takeout-20240101T000000Z"]["level"] == "exact"


def test_similar_level_is_separate(unraid, conn, hoard):
    allow(conn)
    with pytest.raises(changes.ChangeError, match="matching is off"):
        changes.create_archive_removal(conn, hoard, "quarantine", "similar", None)
    b = [p["file_id"] for p in changes.covered_archives(conn, "similar", 8) if p["name"].startswith("takeout-20240202")]
    with pytest.raises(changes.ChangeError, match="any more"):
        changes.create_archive_removal(conn, hoard, "quarantine", "exact", None, b)  # not 100% exact
    aid = changes.create_archive_removal(conn, hoard, "quarantine", "similar", 8, b)
    assert run(unraid, aid)["done"] == 1
    assert not (hoard / "disk2/Backups/Takeout/takeout-20240202T000000Z-001.zip").exists()


def test_each_archive_is_checked_again_before_removal(unraid, conn, hoard):
    m = hoard
    allow(conn)
    aid = changes.create_archive_removal(conn, m, "quarantine", "exact", None)
    # after you confirmed, the unzipped copy of one file changed
    pdf = m / "disk1/Photos/Trip/notes.pdf"
    pdf.write_bytes(os.urandom(80_000))
    os.utime(pdf, (time.time() + 5, time.time() + 5))
    run(unraid, aid)
    items = {r["src_user"].rsplit("/", 1)[1]: r for r in conn.execute(
        "SELECT * FROM action_items WHERE action_id = ?", (aid,))}
    part1 = items["takeout-20240101T000000Z-001.zip"]
    assert part1["status"] == "skipped" and "notes.pdf" in part1["note"]
    assert (m / "disk2/Backups/Takeout/takeout-20240101T000000Z-001.zip").exists()


def test_archive_itself_changed_is_skipped(unraid, conn, hoard):
    m = hoard
    allow(conn)
    aid = changes.create_archive_removal(conn, m, "quarantine", "exact", None)
    zp = m / "disk2/Backups/Takeout/takeout-20240101T000000Z-001.zip"
    os.utime(zp, (time.time() + 9, time.time() + 9))
    run(unraid, aid)
    r = conn.execute("SELECT status, note FROM action_items WHERE action_id = ? AND src_user LIKE '%-001.zip'",
                     (aid,)).fetchone()
    assert r["status"] == "skipped" and "changed" in r["note"] and zp.exists()


def test_removed_disk_copy_drops_the_archive_below_100(unraid, conn, hoard):
    """Removing the loose copy an archive counted on refreshes its coverage."""
    m = hoard
    allow(conn)
    write(m / "disk1/Photos/Old/notes.pdf", (m / "disk1/Photos/Trip/notes.pdf").read_bytes())
    scan(unraid)
    gid = conn.execute("""SELECT g.id FROM groups g JOIN group_members gm ON gm.group_id = g.id
                          JOIN files f ON f.id = gm.file_id WHERE f.name = 'notes.pdf' AND f.dir = 'Old'""").fetchone()[0]
    keep = conn.execute("SELECT id FROM files WHERE name = 'notes.pdf' AND dir = 'Old'").fetchone()[0]
    changes.mark_group(conn, gid, keep)
    run(unraid, changes.create_removal(conn, m, "quarantine"))
    assert by_label(conn)["takeout-20240101T000000Z"]["level"] == "exact"  # Old/notes.pdf still holds it
    (m / "disk1/Photos/Old/notes.pdf").unlink()
    scan(unraid)
    assert by_label(conn)["takeout-20240101T000000Z"]["level"] is None


def test_archive_removal_pages(unraid, conn, hoard):
    from tests.test_web import make_client

    with make_client(unraid) as client:
        r = client.get("/archives")
        assert "100% exact · remove…" in r.text and "100% with similar · review…" in r.text
        assert "/archives/remove?level=exact" in r.text
        r = client.get("/archives/remove")
        assert r.status_code == 200 and "Changes are off" in r.text and "takeout-20240101T000000Z" in r.text
        assert "takeout-20240202T000000Z" not in r.text.split("<table")[1]  # not at the exact level
        assert "1 JSON file goes with it" in " ".join(r.text.split())
        ids = [p["file_id"] for p in changes.covered_archives(conn, "exact", None)]
        r = client.post("/archives/remove", data={"level": "exact", "file_id": ids, "mode": "quarantine"}, follow_redirects=False)
        assert r.status_code == 303 and "turned+off" in r.headers["location"]
        allow(conn)
        pid = ids[0]
        r = client.get(f"/archives/{pid}")
        assert "Remove this archive…" in r.text and "100%</strong> exact" in r.text
        r = client.get(f"/archives/remove?id={pid}")
        assert "takeout-20240101T000000Z-002.zip" in r.text  # both parts listed
        r = client.post("/archives/remove", data={"level": "exact", "file_id": ids, "mode": "quarantine", "one": pid},
                        follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"].startswith("/changes/")
        r = client.get(r.headers["location"])
        assert r.status_code == 200 and "Remove 2 archives (100% exact)" in r.text
        assert client.get("/archives/remove?level=similar").status_code == 200


def test_removal_page_reads_the_saved_counts_not_every_member(unraid, conn, hoard, monkeypatch):
    """A user's "Remove them..." on 1.9M files: the page worked out every member
    of every archive again (284 s cold on a 2M-file index) to list 3 archives
    the Archives tab already knew. It now lists them from the saved counts;
    each is checked member by member just before removal."""
    import deedoop.archive_index as ai
    from tests.test_web import make_client

    real, read = ai.live_coverage, []
    monkeypatch.setattr(ai, "live_coverage", lambda c, fid, t: read.append(fid) or real(c, fid, t))
    sql: list[str] = []
    conn.set_trace_callback(sql.append)
    assert [p["name"] for p in changes.covered_archives(conn, "exact", None)] == [
        "takeout-20240101T000000Z-001.zip", "takeout-20240101T000000Z-002.zip"]
    assert len(changes.covered_archives(conn, "similar", 8)) == 3
    conn.set_trace_callback(None)
    assert read == []
    assert not [q for q in sql if "container_id IN" in q]  # no archive's members were read
    with make_client(unraid) as client:
        r = client.get("/archives/remove")
        assert "takeout-20240101T000000Z" in r.text and "1 more archive is" in " ".join(r.text.split())
        assert "takeout-20240202T000000Z" in client.get("/archives/remove?level=similar").text
    assert read == []
    allow(conn)
    aid = changes.create_archive_removal(conn, hoard, "quarantine", "exact", None)
    assert read == []
    assert run(unraid, aid)["done"] == 2
    assert read  # the full check, just before removal


def test_sc2_archives_outside_the_writable_folders_are_left_alone(unraid, conn, hoard, mounts):
    from tests.conftest import mountinfo

    m = hoard
    allow(conn)
    mounts(mountinfo(str(m), ("", "ro", "tmpfs"), ("disk1/Photos", "rw", "xfs")))
    with pytest.raises(changes.ChangeError, match="outside the writable folders"):
        changes.create_archive_removal(conn, m, "quarantine", "exact", None)
    # a writable Takeout subfolder: the quarantine goes at its top, in the same mount
    mounts(mountinfo(str(m), ("", "ro", "tmpfs"), ("disk2/Backups/Takeout", "rw", "xfs")))
    aid = changes.create_archive_removal(conn, m, "quarantine", "exact", None)
    assert run(unraid, aid)["done"] == 2
    assert (m / f"disk2/Backups/Takeout/.deedoop-quarantine/{aid}/takeout-20240101T000000Z-001.zip").exists()


# -- issue #65: files inside an archive that the index could not hold ----------------


def _tar(entries: list[tuple[str, bytes]]) -> bytes:
    import io
    import tarfile

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as t:
        for name, data in entries:
            ti = tarfile.TarInfo(name)
            ti.size = len(data)
            t.addfile(ti, io.BytesIO(data))
    return buf.getvalue()


def test_an_appended_tar_is_never_fully_covered(unraid, conn):
    """``tar -r`` appends a newer version under the same path. The index holds
    one row per path, so the newer one was never compared: no 100%."""
    m = unraid.mnt
    old, new = b"old version " * 5000, b"NEW version " * 5000
    write(m / "disk1/Photos/loose/notes.txt", old)
    write(m / "disk1/Photos/Backups/backup.tar", _tar([("notes.txt", old), ("notes.txt", new)]))
    db.set_settings(conn, {"shares": ["Photos"], "archives_everywhere": True})
    scan(unraid)
    allow(conn)
    assert changes.covered_archives(conn, "exact", None) == []
    a = conn.execute("SELECT unstored, cov_new FROM archives").fetchone()
    assert a["unstored"] == 1 and a["cov_new"] == 1


def test_a_zip_indexed_before_counts_its_repeated_names_before_removal(unraid, conn):
    """A zip indexed by an older version has no count yet: it is offered, but
    its central directory is listed again just before removal."""
    import zipfile

    m = unraid.mnt
    old, new = os.urandom(20_000), os.urandom(20_000)
    write(m / "disk1/Photos/loose/a.bin", old)
    p = m / "disk1/Photos/Backups/dup.zip"
    p.parent.mkdir(parents=True, exist_ok=True)
    import warnings

    with warnings.catch_warnings():
        warnings.simplefilter("ignore")  # zipfile warns about the duplicate name
        with zipfile.ZipFile(p, "w") as z:
            z.writestr("a.bin", old)
            z.writestr("a.bin", new)
    db.set_settings(conn, {"shares": ["Photos"], "archives_everywhere": True})
    scan(unraid)
    allow(conn)
    conn.execute("UPDATE archives SET unstored = NULL")  # as left by an older version
    refresh_coverage(conn)  # ...which saved its counts without the repeated name
    rows = changes.covered_archives(conn, "exact", None)
    assert [r["name"] for r in rows] == ["dup.zip"]
    aid = changes.create_archive_removal(conn, m, "quarantine", "exact", None)
    run(unraid, aid)
    item = changes.action_items(conn, aid)[0][0]
    assert item["status"] == "skipped" and "could not be compared" in item["note"]
    assert p.exists()


def test_an_old_tar_waits_for_the_next_scan(unraid, conn):
    m = unraid.mnt
    data = os.urandom(20_000)
    write(m / "disk1/Photos/loose/a.bin", data)
    write(m / "disk1/Photos/Backups/one.tar", _tar([("a.bin", data)]))
    db.set_settings(conn, {"shares": ["Photos"], "archives_everywhere": True})
    scan(unraid)
    assert [r["name"] for r in changes.covered_archives(conn, "exact", None)] == ["one.tar"]
    conn.execute("UPDATE archives SET unstored = NULL")  # as left by an older version
    assert changes.covered_archives(conn, "exact", None) == []
    scan(unraid)  # read once more
    assert [r["name"] for r in changes.covered_archives(conn, "exact", None)] == ["one.tar"]


# -- issue #66: "exact or similar" counts only similar photos chosen in Review -------


def test_a_similar_photo_counts_only_once_kept_in_review(unraid, conn):
    """A Takeout's original and a recompressed copy on disk look alike. That is
    not enough to remove the original: only once Review keeps the loose copy."""
    from deedoop import similar
    from tests.test_similar import jpg, saver, scene

    m = unraid.mnt
    write(m / "disk1/Photos/Trip/small.jpg", saver(scene(3)))  # Storage saver copy
    write(m / "disk2/Backups/Takeout/takeout-20240404T000000Z-001.zip", make_zip({GP + "orig.jpg": jpg(scene(3))}))
    for share in ("Photos", "Backups"):
        (m / "user" / share).mkdir(parents=True, exist_ok=True)
    db.set_settings(conn, {"shares": ["Photos", "Backups"]})
    scan(unraid)
    allow(conn)
    loose = conn.execute("SELECT id FROM files WHERE name = 'small.jpg'").fetchone()[0]
    member = conn.execute("SELECT id FROM files WHERE name = 'orig.jpg'").fetchone()[0]
    assert conn.execute("SELECT 1 FROM similar_pairs WHERE ? IN (a, b) AND ? IN (a, b)", (loose, member)).fetchone()
    assert changes.covered_archives(conn, "similar", 8) == []  # looks alike, nobody chose
    a, b = sorted((loose, member))
    similar.decide(conn, a, b, "keep_a" if a == loose else "keep_b")  # keep the loose copy
    rows = changes.covered_archives(conn, "similar", 8)
    assert [r["name"] for r in rows] == ["takeout-20240404T000000Z-001.zip"]
    aid = changes.create_archive_removal(conn, m, "quarantine", "similar", 8)
    run(unraid, aid)
    assert changes.action_items(conn, aid)[0][0]["status"] == "done"


def test_similar_removal_page_is_quick_and_the_job_keeps_a_takeout_whole(unraid, conn, monkeypatch):
    """Found live: "Check and remove..." (then "Review...") at "exact or similar"
    read every member of 14 Takeout parts again before the page showed, minutes
    on an array disk. The page now lists them from the saved counts. The job
    checks the similar photos, and a Takeout part with one nobody chose in
    Review keeps every part of that Takeout where it is (issue #66)."""
    import deedoop.archive_index as ai
    from deedoop import similar
    from tests.test_similar import jpg, saver, scene
    from tests.test_web import make_client

    m = unraid.mnt
    exact = jpg(scene(5))
    write(m / "disk1/Photos/Trip/small.jpg", saver(scene(3)))  # Storage saver copy of part 2's photo
    write(m / "disk1/Photos/Trip/same.jpg", exact)  # byte-for-byte copy of part 1's photo
    p1 = m / "disk2/Backups/Takeout/takeout-20240404T000000Z-001.zip"
    p2 = m / "disk2/Backups/Takeout/takeout-20240404T000000Z-002.zip"
    write(p1, make_zip({GP + "same.jpg": exact}))
    write(p2, make_zip({GP + "orig.jpg": jpg(scene(3))}))
    for share in ("Photos", "Backups"):
        (m / "user" / share).mkdir(parents=True, exist_ok=True)
    db.set_settings(conn, {"shares": ["Photos", "Backups"]})
    scan(unraid)
    allow(conn)
    read: list[int] = []
    real = ai.live_coverage
    monkeypatch.setattr(ai, "live_coverage", lambda c, fid, t: read.append(fid) or real(c, fid, t))
    with make_client(unraid) as client:
        page = " ".join(client.get("/archives/remove?level=similar").text.split())
        assert "takeout-20240404T000000Z" in page and "1 similar photo</a> to choose in Review" in page
        assert "Check and remove…" in client.get("/archives").text
    assert read == []  # no archive's members were read for the page
    aid = changes.create_archive_removal(conn, m, "quarantine", "similar", 8)
    assert read == []
    run(unraid, aid)
    items = changes.action_items(conn, aid)[0]
    assert [i["status"] for i in items] == ["skipped", "skipped"]
    assert "another part of this Takeout" in items[0]["note"] and "in Review first" in items[1]["note"]
    assert p1.exists() and p2.exists()  # neither part went: a Takeout goes whole or not at all
    loose = conn.execute("SELECT id FROM files WHERE name = 'small.jpg'").fetchone()[0]
    member = conn.execute("SELECT id FROM files WHERE name = 'orig.jpg'").fetchone()[0]
    a, b = sorted((loose, member))
    similar.decide(conn, a, b, "keep_a" if a == loose else "keep_b")  # keep the loose copy
    aid = changes.create_archive_removal(conn, m, "quarantine", "similar", 8)
    run(unraid, aid)
    assert [i["status"] for i in changes.action_items(conn, aid)[0]] == ["done", "done"]
    assert not p1.exists() and not p2.exists()


def test_a_json_file_counts_in_an_archive_that_is_not_a_takeout(unraid, conn):
    """Issue #67: only a Takeout's small JSON files are Google's own. In any other
    archive, a settings.json may be the one file it holds that is nowhere else."""
    m = unraid.mnt
    doc = os.urandom(80_000)
    write(m / "disk1/Photos/loose/notes.pdf", doc)
    write(m / "disk1/Photos/Projects/project.zip", make_zip({"p/notes.pdf": doc, "p/settings.json": b'{"x": 1}'}))
    write(m / "disk1/Photos/Projects/takeout-20240101T000000Z-001.zip",
          make_zip({"Takeout/Drive/notes.pdf": doc, "Takeout/Drive/info.json": b'{"x": 2}'}))
    db.set_settings(conn, {"shares": ["Photos"], "archives_everywhere": True})
    scan(unraid)
    allow(conn)
    covered = {e["name"] for e in changes.covered_archives(conn, "exact", None)}
    assert covered == {"takeout-20240101T000000Z-001.zip"}
    a = conn.execute("SELECT a.cov_new, a.media_members FROM archives a JOIN files f ON f.id = a.file_id "
                     "WHERE f.name = 'project.zip'").fetchone()
    assert (a["cov_new"], a["media_members"]) == (1, 2)


def test_locked_remove_button_names_and_links_the_blocking_job(unraid, conn, hoard):
    """With a job running, the locked Remove button says which job it waits for
    and links to its log, instead of an anonymous "the current job"."""
    from tests.test_web import make_client

    allow(conn)
    with make_client(unraid) as client:
        # Added once the app is up: at start, a "running" job left over is a restart's.
        conn.execute("INSERT INTO jobs(type, params, state, created_at) VALUES ('scan', '{}', 'running', 0)")
        jid = conn.execute("SELECT id FROM jobs WHERE state = 'running'").fetchone()["id"]
        for path in ("/archives/remove", "/setup", "/"):
            page = client.get(path).text
            assert f'<a href="/log?job={jid}">Scan #{jid}</a>' in page, path
            assert "the current job" not in page and "current scan" not in page, path
        r = client.post("/setup/benchmark", follow_redirects=False)
        assert f"Scan+%23{jid}" in r.headers["location"]


def test_partial_takeout_file_ids_are_rejected(unraid, conn, hoard):
    from tests.test_web import make_client

    m = hoard
    allow(conn)
    # 1) Part 1 is exact-covered; Part 2 is JSON-only (covered as part of the set).
    # Passing only Part 1's file_id must be rejected (all parts of a set must be included).
    parts = changes.covered_archives(conn, "exact", None)
    assert len(parts) == 2
    p1_id = parts[0]["file_id"]
    assert changes.covered_archives(conn, "exact", None, [p1_id]) == []
    with pytest.raises(changes.ChangeError, match="No archive"):
        changes.create_archive_removal(conn, m, "quarantine", "exact", None, [p1_id])
    with make_client(unraid) as client:
        r = client.post("/archives/remove", data={"level": "exact", "file_id": [p1_id], "mode": "quarantine"},
                        follow_redirects=False)
        assert r.status_code == 303 and "error=" in r.headers["location"]

    # 2) Even if Part 2 has an uncovered file/error, passing only Part 1's file_id returns [].
    p2_id = parts[1]["file_id"]
    conn.execute("UPDATE archives SET error = 'corrupt' WHERE file_id = ?", (p2_id,))
    assert changes.covered_archives(conn, "exact", None, [p1_id]) == []
    assert changes.covered_archives(conn, "exact", None, [p1_id, p2_id]) == []


def test_exact_takeout_keeps_all_parts_when_any_part_is_uncovered(unraid, conn):
    """At exact level too, a Takeout goes with all its parts or not at all:
    if Part 2's loose copy changed before removal, Part 1 stays; and if Part 1
    was skipped first, Part 2 stays too."""
    m = unraid.mnt
    pic = jpeg(photo(51), exif={0x010F: "Canon"})
    doc = os.urandom(80_000)
    write(m / "disk1/Photos/Trip/IMG_1.JPG", pic)
    write(m / "disk1/Photos/Trip/notes.pdf", doc)
    t = m / "disk2/Backups/Takeout"
    p1 = write(t / "takeout-20240505T000000Z-001.zip", make_zip({GP + "IMG_1.JPG": pic}))
    p2 = write(t / "takeout-20240505T000000Z-002.zip", make_zip({GP + "notes.pdf": doc}))
    for share in ("Photos", "Backups"):
        (m / "user" / share).mkdir(parents=True, exist_ok=True)
    db.set_settings(conn, {"shares": ["Photos", "Backups"]})
    scan(unraid)
    allow(conn)

    # Case A: Part 2's loose copy changed after confirm -> Part 1 refuses via _set_uncovered
    aid = changes.create_archive_removal(conn, m, "quarantine", "exact", None)
    pdf = m / "disk1/Photos/Trip/notes.pdf"
    pdf.write_bytes(os.urandom(80_000))
    os.utime(pdf, (time.time() + 5, time.time() + 5))
    run(unraid, aid)
    items = changes.action_items(conn, aid)[0]
    assert [i["status"] for i in items] == ["skipped", "skipped"]
    assert "another part of this Takeout" in items[0]["note"]
    assert p1.exists() and p2.exists()

    # Restore notes.pdf and rescan; Case B: Part 1's loose copy changed -> Part 1 skipped, Part 2 skipped too
    write(pdf, doc, mtime=time.time() + 10)
    scan(unraid)
    aid2 = changes.create_archive_removal(conn, m, "quarantine", "exact", None)
    jpg = m / "disk1/Photos/Trip/IMG_1.JPG"
    jpg.write_bytes(jpeg(photo(52), exif={0x010F: "Canon"}))
    os.utime(jpg, (time.time() + 15, time.time() + 15))
    run(unraid, aid2)
    items2 = changes.action_items(conn, aid2)[0]
    assert [i["status"] for i in items2] == ["skipped", "skipped"]
    assert "another part of this Takeout" in items2[1]["note"]
    assert p1.exists() and p2.exists()
