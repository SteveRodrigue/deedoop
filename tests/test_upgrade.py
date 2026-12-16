"""Big database upgrades run in batches, can stop and pick up again, and show
their progress (found live: moving ~2.6M files' song and video fingerprints out
of hashes ran as one transaction for hours on an array disk, with no progress
on the waiting page, and a restart threw it all away)."""

import logging

import pytest
from fastapi.testclient import TestClient

from deedoop import db
from deedoop.buildinfo import build_label
from deedoop.web.startup import StartupGate, eta

FP = next(i for i, m in enumerate(db.MIGRATIONS) if getattr(m, "name", "") == "fingerprints")
SORT = next(i for i, m in enumerate(db.MIGRATIONS) if getattr(m, "name", "") == "review_sort")


def _before_fingerprints(path, files=50):
    """An index as v0.30.0 left it: fingerprints still in hashes."""
    db.init(path)
    c = db.connect(path)
    c.execute("DROP TRIGGER files_changed_fingerprint")
    c.execute("DROP TABLE fingerprints")
    c.execute("ALTER TABLE archives DROP COLUMN unstored")  # later upgrades
    c.execute("ALTER TABLE archives DROP COLUMN resume_at")
    c.execute("DROP INDEX marks_size")  # later upgrade
    c.execute("ALTER TABLE marks DROP COLUMN size")
    c.execute(f"PRAGMA user_version={FP}")
    c.execute("INSERT INTO roots(id, path, disk, user_path, created_at) VALUES (1, '/mnt/disk1/M', 'disk1', 'x', 0)")
    for i in range(1, files + 1):
        c.execute("INSERT INTO files(id, root_id, dir, name, size, mtime_ns, dev, inode, nlink, ext, last_seen_run) "
                  "VALUES (?, 1, '', ?, 10, 0, 1, ?, 1, 'mp3', 1)", (i, f"{i}.mp3", i))
        c.execute("INSERT INTO hashes(file_id, kind, value) VALUES (?, ?, ?), (?, 'blake3', ?)",
                  (i, "afp" if i % 2 else "vfp", bytes([i]) * 64, i, bytes([i]) * 8))
    c.close()


def _check_moved(path, files=50):
    c = db.connect(path)
    try:
        assert c.execute("PRAGMA user_version").fetchone()[0] == len(db.MIGRATIONS)
        rows = c.execute("SELECT file_id, kind, value FROM fingerprints ORDER BY file_id").fetchall()
        assert [(r[0], r[1], r[2]) for r in rows] == [
            (i, "afp" if i % 2 else "vfp", bytes([i]) * 64) for i in range(1, files + 1)]
        assert c.execute("SELECT COUNT(*) FROM hashes WHERE kind IN ('afp', 'vfp')").fetchone()[0] == 0
        assert c.execute("SELECT COUNT(*) FROM hashes WHERE kind = 'blake3'").fetchone()[0] == files
        assert c.execute("SELECT 1 FROM sqlite_master WHERE name = 'hashes_kind_value'").fetchone()
        plan = " ".join(r[3] for r in c.execute("EXPLAIN QUERY PLAN SELECT file_id FROM hashes WHERE kind = 'blake3' AND value = x'00'"))
        assert "hashes_kind_value" in plan
    finally:
        c.close()


def test_fingerprints_move_in_batches_that_each_commit(tmp_path, monkeypatch):
    path = tmp_path / "deedoop.db"
    _before_fingerprints(path)
    monkeypatch.setattr(db, "FINGERPRINT_BATCH_IDS", 7)
    commits = []
    real = db._report

    def report(log, done, total, last):
        c = db.connect(path)  # another connection sees each batch as soon as it is done
        commits.append(c.execute("SELECT COUNT(*) FROM fingerprints").fetchone()[0])
        c.close()
        real(log, done, total, last)

    monkeypatch.setattr(db, "_report", report)
    db.init(path)
    assert commits == [min(n, 50) for n in range(7, 57, 7)]
    _check_moved(path)
    assert not db.PROGRESS.active  # the page goes back to "Now: ..." once done


def test_a_restart_in_the_middle_picks_up_where_it_stopped(tmp_path, monkeypatch):
    path = tmp_path / "deedoop.db"
    _before_fingerprints(path)
    monkeypatch.setattr(db, "FINGERPRINT_BATCH_IDS", 10)
    real, calls = db._report, []

    def crash(log, done, total, last):
        calls.append(done)
        if len(calls) == 3:
            raise KeyboardInterrupt("the container was stopped")
        real(log, done, total, last)

    monkeypatch.setattr(db, "_report", crash)
    with pytest.raises(KeyboardInterrupt):
        db.init(path)
    c = db.connect(path)
    assert c.execute("PRAGMA user_version").fetchone()[0] == FP  # not done yet
    # nothing lost and nothing twice: each fingerprint is in exactly one table
    moved = c.execute("SELECT COUNT(*) FROM fingerprints").fetchone()[0]
    left = c.execute("SELECT COUNT(*) FROM hashes WHERE kind IN ('afp', 'vfp')").fetchone()[0]
    assert moved == 30 and moved + left == 50
    c.close()
    assert not db.PROGRESS.active

    monkeypatch.setattr(db, "_report", real)
    seen = []
    monkeypatch.setattr(db, "_report", lambda log, done, total, last: (seen.append((done, total)), real(log, done, total, last)))
    db.init(path)
    assert seen[0] == (10, 20)  # only the 20 file ids still to do
    _check_moved(path)


def test_an_upgrade_from_14_reports_each_step(tmp_path, monkeypatch, caplog):
    """Steve's case: 14 -> 17 and on, versions 16 and 17 in batches."""
    path = tmp_path / "deedoop.db"
    _before_fingerprints(path)
    c = db.connect(path)
    for t in ("similar_pairs", "media_pairs"):
        for k in ("size", "name", "folder", "date"):
            c.execute(f"DROP INDEX {t}_{k}")
        for k in ("size", "name", "folder", "date"):
            c.execute(f"ALTER TABLE {t} DROP COLUMN sort_{k}")
    c.execute("INSERT INTO similar_pairs(a, b, pdist, ddist) VALUES (1, 2, 0, 0), (3, 4, 1, 1)")
    c.execute(f"PRAGMA user_version={SORT - 1}")
    c.close()
    seen = []
    real = db._report
    monkeypatch.setattr(db, "_report", lambda log, done, total, last: (
        seen.append((db.PROGRESS.step, db.PROGRESS.steps, db.PROGRESS.label)), real(log, done, total, last)))
    with caplog.at_level(logging.WARNING, logger="deedoop.db"):
        db.init(path)
    steps = len(db.MIGRATIONS) - 14
    assert (2, steps, db.MIGRATIONS[SORT].label) in seen and (3, steps, db.MIGRATIONS[FP].label) in seen
    assert f"from version 14 to {len(db.MIGRATIONS)}" in caplog.text and "100%" in caplog.text
    _check_moved(path)
    c = db.connect(path)
    assert [r[0] for r in c.execute("SELECT sort_size FROM similar_pairs ORDER BY a")] == [10, 10]
    c.close()


def test_review_sort_keys_resume_after_a_stop(tmp_path, monkeypatch):
    path = tmp_path / "deedoop.db"
    _before_fingerprints(path)
    c = db.connect(path)
    c.execute("DROP INDEX similar_pairs_date")
    c.execute("ALTER TABLE similar_pairs DROP COLUMN sort_date")  # the stop came after some columns were added
    c.execute("INSERT INTO similar_pairs(a, b, pdist, ddist) VALUES (1, 2, 0, 0), (40, 41, 1, 1)")
    c.execute(f"PRAGMA user_version={SORT}")
    c.close()
    monkeypatch.setattr(db, "PAIR_BATCH_IDS", 5)
    db.init(path)
    c = db.connect(path)
    assert [tuple(r) for r in c.execute("SELECT a, sort_size, sort_name FROM similar_pairs ORDER BY a")] == [
        (1, 10, "1.mp3"), (40, 10, "40.mp3")]
    assert c.execute("SELECT sort_date FROM similar_pairs WHERE a = 1").fetchone()[0]
    c.close()


def test_little_free_space_is_a_warning_on_the_page(tmp_path, monkeypatch, caplog):
    path = tmp_path / "deedoop.db"
    _before_fingerprints(path)
    monkeypatch.setattr(db, "free_space", lambda p: 100 << 20)
    warned = []
    real = db._report
    monkeypatch.setattr(db, "_report", lambda *a: (warned.append(db.PROGRESS.warning), real(*a)))
    with caplog.at_level(logging.WARNING, logger="deedoop.db"):
        db.init(path)
    assert warned and "Only 0.1 GB is free" in warned[0]
    assert "Only 0.1 GB is free" in caplog.text
    _check_moved(path)  # a warning, not a stop: freed pages are reused


def test_the_waiting_page_shows_the_step_progress_and_version(monkeypatch):
    import threading

    release = threading.Event()
    gate = StartupGate(lambda: release.wait(10) or None)
    p = db.PROGRESS
    try:
        with TestClient(gate) as client:
            page = client.get("/").text
            assert f"deedoop {build_label()}" in page  # the build, as in the footer
            p.steps, p.step, p.label, p.done, p.total = 3, 3, "Moving <fingerprints>", 470, 1000
            p.started -= 3600
            p.warning = "Only 0.1 GB is free"
            page = client.get("/").text
            assert "Step 3 of 3: Moving &lt;fingerprints&gt;" in page
            assert '<progress max="100" value="47.0">' in page and "47% (470 of 1,000)" in page
            assert "left" in page and "Only 0.1 GB is free" in page
            assert "<script" not in page
            release.set()
            assert gate.ready.wait(10)
    finally:
        p.reset()


def test_failed_page_shows_the_version_too():
    def prepare():
        raise OSError("disk full")

    gate = StartupGate(prepare)
    with TestClient(gate) as client:
        assert gate.ready.wait(10)
        assert f"deedoop {build_label()}" in client.get("/").text


@pytest.mark.parametrize(("elapsed", "pct", "text"), [
    (5, 50, ""), (600, 0.5, ""), (60, 50, "about 1\u00a0min left"), (3600, 25, "about 3\u00a0h 00\u00a0min left"),
    (20, 90, "less than a minute left"), (100, 100, "")])
def test_eta(elapsed, pct, text):
    assert eta(elapsed, pct) == text


LEAN = next(i for i, m in enumerate(db.MIGRATIONS) if getattr(m, "name", "") == "lean_pairs")


def _before_lean_pairs(path, photos=60):
    """An index from before 0.46: every similar pair carries its sort keys, the
    sort indexes hold them all. Even ids are loose photos, odd ids archive members."""
    db.init(path)
    c = db.connect(path)
    c.execute("DROP TABLE similar_pairs")
    c.execute("""CREATE TABLE similar_pairs (
        a INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
        b INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
        pdist INTEGER NOT NULL, ddist INTEGER NOT NULL, sort_size INTEGER, sort_name TEXT, sort_folder TEXT,
        sort_date TEXT, PRIMARY KEY (a, b)) WITHOUT ROWID""")
    c.execute("CREATE INDEX similar_pairs_b ON similar_pairs(b)")
    c.execute("CREATE INDEX similar_pairs_dist ON similar_pairs(pdist, ddist, a, b)")
    for stmt in db._split(db.review_sort.index_sql("similar_pairs")):
        c.execute(stmt)
    c.execute(f"PRAGMA user_version={LEAN}")
    c.execute("INSERT INTO roots(id, path, disk, user_path, created_at) VALUES (1, '/mnt/disk1/P', 'disk1', '/mnt/user/P', 0)")
    c.execute("INSERT INTO files(id, root_id, dir, name, size, mtime_ns, dev, inode, nlink, ext, last_seen_run) "
              "VALUES (1000, 1, '', 'takeout.zip', 1, 0, 1, 1000, 1, 'zip', 1)")
    for i in range(1, photos + 1):
        c.execute("INSERT INTO files(id, root_id, dir, name, container_id, size, mtime_ns, dev, inode, nlink, ext, "
                  "last_seen_run) VALUES (?, 1, 'd', ?, ?, ?, 0, 1, ?, 1, 'jpg', 1)",
                  (i, f"{i}.jpg", 0 if i % 2 == 0 else 1000, i, i))
    pairs = [(a, b) for a in range(1, photos + 1) for b in (a + 1, a + 2) if b <= photos]
    c.executemany("INSERT INTO similar_pairs(a, b, pdist, ddist, sort_size, sort_name, sort_folder, sort_date) "
                  "VALUES (?, ?, 1, 2, ?, ?, '/mnt/user/P/d', '2020-01-01 00:00:00')",
                  [(a, b, b, f"{a}.jpg") for a, b in pairs])
    c.close()
    return pairs


def _check_lean(path, pairs):
    c = db.connect(path)
    assert c.execute("PRAGMA user_version").fetchone()[0] == len(db.MIGRATIONS)
    rows = {(r[0], r[1]): tuple(r)[2:] for r in c.execute("SELECT * FROM similar_pairs")}
    assert set(rows) == set(pairs)  # every pair is still there, once
    for (a, b), (pd, dd, *keys) in rows.items():
        assert (pd, dd) == (1, 2)
        if a % 2 == 0 and b % 2 == 0:  # two loose photos: Review shows it, keys kept
            assert keys == [b, f"{a}.jpg", "/mnt/user/P/d", "2020-01-01 00:00:00"]
        else:  # with an archive member: only the coverage report reads it
            assert keys == [None, None, None, None]
    idx = {r[0]: r[1] for r in c.execute("SELECT name, sql FROM sqlite_master WHERE tbl_name = 'similar_pairs' "
                                         "AND type = 'index' AND sql IS NOT NULL")}
    assert set(idx) == {"similar_pairs_b", "similar_pairs_dist", "similar_pairs_size", "similar_pairs_name",
                        "similar_pairs_folder", "similar_pairs_date"}
    for k in ("size", "name", "folder", "date"):
        assert "WHERE sort_size IS NOT NULL" in idx[f"similar_pairs_{k}"]
    assert not c.execute("SELECT 1 FROM sqlite_master WHERE name = 'similar_pairs_lean'").fetchone()
    assert c.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    # the foreign keys still hold: a file that goes takes its pairs along
    c.execute("DELETE FROM files WHERE id = 2")
    assert not c.execute("SELECT 1 FROM similar_pairs WHERE a = 2 OR b = 2").fetchone()
    c.close()


def test_lean_pairs_keep_keys_only_where_review_shows_them(tmp_path):
    path = tmp_path / "deedoop.db"
    pairs = _before_lean_pairs(path)
    db.init(path)
    from deedoop import similar
    c = db.connect(path)
    for sort in db.review_sort.SORTS:  # every order still lists the shown pairs, and only them
        got = {(r["a"], r["b"]) for r in similar.queue(c, 8, sort=sort, limit=1000)}
        assert got == {p for p in pairs if p[0] % 2 == 0 and p[1] % 2 == 0}, sort
    c.close()
    _check_lean(path, pairs)


def test_lean_pairs_resume_after_a_stop(tmp_path, monkeypatch):
    path = tmp_path / "deedoop.db"
    pairs = _before_lean_pairs(path)
    monkeypatch.setattr(db, "LEAN_PAIRS_BATCH_IDS", 7)
    real, calls = db._report, []

    def crash(log, done, total, last):
        calls.append(done)
        if len(calls) == 3:
            raise KeyboardInterrupt("the container was stopped")
        real(log, done, total, last)

    monkeypatch.setattr(db, "_report", crash)
    with pytest.raises(KeyboardInterrupt):
        db.init(path)
    c = db.connect(path)
    assert c.execute("PRAGMA user_version").fetchone()[0] == LEAN  # not done yet
    assert c.execute("SELECT MAX(a) FROM similar_pairs_lean").fetchone()[0] == 20  # three batches of 7 ids
    assert c.execute("SELECT COUNT(*) FROM similar_pairs").fetchone()[0] == len(pairs)  # the old table untouched
    c.close()
    monkeypatch.setattr(db, "_report", real)
    db.init(path)
    _check_lean(path, pairs)


def test_lean_pairs_resume_after_the_old_table_went(tmp_path, monkeypatch):
    """A stop while the indexes were built again: the copy is not started over."""
    path = tmp_path / "deedoop.db"
    pairs = _before_lean_pairs(path)
    real_split, built = db._split, []

    def stop_in_indexes(script):
        out = real_split(script)
        if "similar_pairs_dist" in script and not built:
            built.append(1)
            return out[:2] + ["SELECT stop_here()"]
        return out
    monkeypatch.setattr(db, "_split", stop_in_indexes)
    with pytest.raises(Exception, match="stop_here"):
        db.init(path)
    monkeypatch.setattr(db, "_split", real_split)
    c = db.connect(path)
    assert not c.execute("SELECT 1 FROM sqlite_master WHERE name = 'similar_pairs_lean'").fetchone()
    assert not c.execute("SELECT 1 FROM sqlite_master WHERE name = 'similar_pairs_folder'").fetchone()
    c.close()
    db.init(path)
    _check_lean(path, pairs)


def test_lean_pairs_picks_up_where_0_46_0_stopped(tmp_path):
    """Steve's server stopped answering during 0.46.0's upgrade: after the old
    table was replaced, with only some new indexes built. The copy must not
    start again (it would find the folder index gone and similar_pairs_b back)."""
    path = tmp_path / "deedoop.db"
    pairs = _before_lean_pairs(path)
    db.init(path)  # done once ...
    c = db.connect(path)
    for k in ("dist", "size", "name", "folder", "date"):  # ... then back to "only similar_pairs_b built"
        c.execute(f"DROP INDEX similar_pairs_{k}")
    c.execute("UPDATE similar_pairs SET pdist = 1")
    c.execute(f"PRAGMA user_version={LEAN}")
    copied = []
    c.close()
    real = db._report
    try:
        db._report = lambda *a: (copied.append(a), real(*a))
        db.init(path)
    finally:
        db._report = real
    assert copied == []  # nothing copied a second time
    _check_lean(path, pairs)
