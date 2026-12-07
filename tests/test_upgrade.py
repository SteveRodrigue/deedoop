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
