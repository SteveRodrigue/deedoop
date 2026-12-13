"""The Dashboard's "In quarantine" tile: files waiting to be deleted for good,
saved as a total that each change, Undo and emptying moves by what it touched
(Steve, 2026-12-13: "a counter for in quarantine files, so we see what could
be deleted"). Never counted by a page, and never counted again by a scan."""

from deedoop import changes, db, totals
from tests.test_change_totals import _job
from tests.test_changes import DATA, allow, dups, fid  # noqa: F401  (fixture)


def _counted_whole(monkeypatch):
    def boom(c):
        raise AssertionError("counted the whole quarantine")
    monkeypatch.setitem(totals.COMPUTES, "quarantine", boom)


def _remove(conn, m) -> int:
    gid = conn.execute("SELECT id FROM groups WHERE method = 'exact'").fetchone()[0]
    changes.mark_group(conn, gid, fid(conn, "a.bin"))
    return changes.create_removal(conn, m, "quarantine")


def _job_of(conn, aid) -> int:
    return conn.execute("SELECT job_id FROM actions WHERE id = ?", (aid,)).fetchone()[0]


def test_a_change_its_undo_and_emptying_move_the_quarantine_total(unraid, conn, dups, monkeypatch):  # noqa: F811
    m = dups
    allow(conn)
    assert not totals.read(conn, "quarantine").ready  # a scan does not count it
    aid = _remove(conn, m)
    _job(unraid, _job_of(conn, aid))  # never saved: counted once, from the journal
    q = totals.read(conn, "quarantine")
    assert q.value == {"files": 1, "bytes": len(DATA)} and q.job_type == "action"

    with monkeypatch.context() as mp:
        _counted_whole(mp)
        _job(unraid, changes.request_undo(conn, m, aid))
        assert totals.read(conn, "quarantine").value == {"files": 0, "bytes": 0}
        aid = _remove(conn, m)
        _job(unraid, _job_of(conn, aid))
        assert totals.read(conn, "quarantine").value == {"files": 1, "bytes": len(DATA)}
        _job(unraid, changes.request_purge(conn, m, aid))
        assert totals.read(conn, "quarantine").value == {"files": 0, "bytes": 0}
    assert totals.quarantine(conn) == {"files": 0, "bytes": 0}


def test_a_scan_never_counts_the_quarantine_and_recount_does(unraid, conn, dups, monkeypatch):  # noqa: F811
    allow(conn)
    _job(unraid, _job_of(conn, _remove(conn, dups)))
    with monkeypatch.context() as mp:
        _counted_whole(mp)
        _job(unraid, db.enqueue_job(conn, "scan", None))
    conn.execute("UPDATE summaries SET value = '{\"files\":7,\"bytes\":7}' WHERE key = 'quarantine'")
    _job(unraid, db.enqueue_job(conn, "recount", None))
    assert totals.read(conn, "quarantine").value == {"files": 1, "bytes": len(DATA)}


def test_saved_once_after_an_upgrade(unraid, conn, dups):  # noqa: F811
    allow(conn)
    _job(unraid, _job_of(conn, _remove(conn, dups)))
    conn.execute("DELETE FROM summaries WHERE key = 'quarantine'")
    assert totals.save_quarantine_if_missing(conn)
    assert totals.read(conn, "quarantine").value["files"] == 1
    assert not totals.save_quarantine_if_missing(conn)
    conn.execute("DELETE FROM summaries WHERE key = 'quarantine'")
    conn.execute("UPDATE action_items SET status = 'purged'")
    assert not totals.save_quarantine_if_missing(conn)  # empty: nothing written
    assert not totals.read(conn, "quarantine").ready


def test_the_dashboard_shows_it_and_links_to_the_changes(unraid, conn, dups):  # noqa: F811
    from tests.test_web import make_client

    allow(conn, quarantine_days=30)
    _job(unraid, _job_of(conn, _remove(conn, dups)))
    with make_client(unraid) as client:
        r = client.get("/")
        assert 'id="quarantine-tile"' in r.text and 'href="/changes#history"' in r.text
        assert "deleted for good after 30 days" in r.text
        assert 'id="history"' in client.get("/changes").text
    conn.execute("UPDATE summaries SET value = '{\"files\":0,\"bytes\":0}' WHERE key = 'quarantine'")
    db.set_settings(conn, {"allow_changes": False})
    with make_client(unraid) as client:
        assert 'id="quarantine-tile"' not in client.get("/").text  # empty, changes off: no tile
