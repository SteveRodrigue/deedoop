"""Setup on a big index: the page reads saved totals and never counts the
index itself (found live in 0.40.1: Setup was slow to respond on ~1.9M files
on an array disk, because it counted the Takeout downloads on every load)."""

from deedoop import queries, totals
from tests.test_thumbs_and_filters import _file, _root
from tests.test_web import make_client


def _takeout(c, root: int, n: int, state: str = "present") -> int:
    fid = _file(c, root, "Downloads", f"takeout-{n}.zip", "zip", state)
    c.execute("INSERT INTO archives(file_id, kind, takeout_set, indexed_at) VALUES (?, 'zip', ?, 0)",
              (fid, f"disk1:Downloads/takeout-{n // 2}"))
    return fid


def test_setup_shows_the_saved_takeout_count_without_counting(unraid, conn, monkeypatch):
    r = _root(conn, "disk1", "Backups")
    for n in range(4):
        _takeout(conn, r, n)
    _takeout(conn, r, 9, state="gone")
    conn.commit()
    totals.refresh(conn, "scan", None, ["disks"])
    assert totals.read(conn, "disks").value["takeout"] == {"sets": 2, "files": 4}

    def counted(*_a, **_k):
        raise AssertionError("Setup counted the Takeout downloads on a page load")

    monkeypatch.setattr(queries, "takeout_found", counted)
    with make_client(unraid) as client:
        page = " ".join(client.get("/setup").text.split())
    assert "2 Takeout downloads (4 archives)" in page


def test_takeout_count_starts_from_the_archives(conn):
    """With a plain JOIN and no ANALYZE, SQLite walked every present file
    (files_size) and looked each one up in archives: seconds on 1.9M files.
    The count has to start from archives, a few rows, even inside a job."""
    calls = []
    conn.set_trace_callback(calls.append)
    try:
        queries.takeout_found(conn)
    finally:
        conn.set_trace_callback(None)
    sql = next(s for s in calls if "takeout_set" in s)
    plan = " | ".join(r[3] for r in conn.execute("EXPLAIN QUERY PLAN " + sql))
    assert "SCAN f" not in plan and "files_size" not in plan, plan
    assert plan.index(" a ") < plan.index(" f "), plan
