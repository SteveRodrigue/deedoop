"""After a change, the archives' coverage moves by the members that share
content with the changed files, instead of every member of every such archive
being worked out again (found live, 2026-12-07: 3 minutes for 25 archives
after Change #20 on ~1.9M files on an array disk)."""

import time

from deedoop import archive_index, changes, db
from deedoop.control import Control, Status
from tests.conftest import scan
from tests.test_archives import takeout  # noqa: F401  (fixture)

COLS = "file_id, media_members, cov_exact, cov_image, COALESCE(cov_similar, 0), cov_archive, cov_new, new_bytes"


def _cov(conn) -> list[tuple]:
    return [tuple(r) for r in conn.execute(f"SELECT {COLS} FROM archives ORDER BY file_id")]  # noqa: S608 - fixed


def _whole(conn) -> list[tuple]:
    """The coverage worked out from scratch, then put back as it was."""
    saved = _cov(conn)
    archive_index.refresh_coverage(conn, changes._threshold(db.get_settings(conn)))
    whole = _cov(conn)
    with db.Tx(conn):
        conn.executemany("UPDATE archives SET media_members = ?, cov_exact = ?, cov_image = ?, cov_similar = ?, "
                         "cov_archive = ?, cov_new = ?, new_bytes = ? WHERE file_id = ?",
                         [(*r[1:], r[0]) for r in saved])
    return whole


def _run(cfg, aid, fn=changes.run_action):
    return fn(changes.RunContext(cfg.db_path, cfg.mnt, aid, Control(), Status()))


def test_removing_loose_copies_moves_the_coverage_of_the_archives_that_hold_them(unraid, conn, takeout,  # noqa: F811
                                                                                 monkeypatch):
    scan(unraid)
    db.set_settings(conn, {"allow_changes": True})
    before = _cov(conn)
    assert before == _whole(conn)
    loose = [r[0] for r in conn.execute("SELECT id FROM files WHERE container_id = 0 AND name IN "
                                        "('IMG_0001.JPG', 'report.pdf') AND state = 'present'")]
    assert len(loose) == 2
    with db.Tx(conn):
        conn.executemany("INSERT INTO marks(file_id, keep_id, method, marked_at, size) VALUES (?, NULL, 'exact', ?, 1)",
                         [(i, time.time()) for i in loose])
    aid = changes.create_removal(conn, unraid.mnt, "quarantine")
    called = []
    real = archive_index.refresh_coverage
    monkeypatch.setattr(archive_index, "refresh_coverage", lambda *a, **k: (called.append(k.get("only")),
                                                                             real(*a, **k))[1])
    _run(unraid, aid)
    assert called in ([], [set()]) or all(not x for x in called), called  # no archive worked out whole
    after = _cov(conn)
    assert after != before
    assert after == _whole(conn)

    _run(unraid, aid, changes.run_undo)
    assert _cov(conn) == before
