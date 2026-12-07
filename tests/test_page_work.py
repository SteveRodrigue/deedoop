"""Pages read what they show (speed plan part B, 2026-12-07): the Duplicates
filters, the Changes list and Review's song and video decisions no longer
read every group, every mark or every pair."""

from __future__ import annotations

import pytest

from deedoop import changes, db, media_similar, queries, totals
from tests import bigindex
from tests.test_web import make_client


@pytest.fixture
def big(unraid):
    ids = bigindex.build(unraid.db_path, 6000)
    return unraid, ids


def _members(c, method: str) -> set[frozenset[int]]:
    return {frozenset(r[0] for r in c.execute("SELECT file_id FROM group_members WHERE group_id = ?", (g,)))
            for (g,) in c.execute("SELECT id FROM groups WHERE method = ?", (method,))}


def test_a_song_decision_rebuilds_the_same_groups_as_a_full_rebuild(big):
    cfg, ids = big
    c = db.connect(cfg.db_path)
    try:
        media_similar.rebuild_groups(c)
        a, b = ids["media_pair"]
        for decision in ("not_dup", "keep_a"):
            assert media_similar.decide(c, a, b, decision)
            media_similar.rebuild_around(c, a, b)
            around = _members(c, "media_similar")
            media_similar.rebuild_groups(c)
            assert around == _members(c, "media_similar")
            media_similar.undo(c, a, b)
            media_similar.rebuild_around(c, a, b)
            around = _members(c, "media_similar")
            media_similar.rebuild_groups(c)
            assert around == _members(c, "media_similar")
    finally:
        c.close()


def test_category_totals_are_saved_with_the_method_counts(big, monkeypatch):
    cfg, _ = big
    c = db.connect(cfg.db_path)
    try:
        want = c.execute("SELECT COUNT(*), SUM(wasted) FROM groups WHERE method = 'exact' AND wasted > 0 "
                         "AND category = 'image'").fetchone()
        saved = totals.read(c, "method_counts").value["by_category"]["exact"]["image"]
        assert tuple(saved) == tuple(want) and want[0] > 0
    finally:
        c.close()

    def counted(*_a, **_k):
        raise AssertionError("the category filter counted the groups on a page load")

    monkeypatch.setattr(queries, "count_groups", counted)
    with make_client(cfg) as client:
        page = " ".join(client.get("/duplicates?category=image").text.split())
    assert f"<strong>{want[0]:,}</strong> groups" in page


def test_other_filters_count_the_biggest_groups_only(big, monkeypatch):
    cfg, _ = big
    monkeypatch.setattr(queries, "GROUP_COUNT_CAP", 7)
    with make_client(cfg) as client:
        page = " ".join(client.get("/duplicates?min_mb=1").text.split())
        assert "<strong>7+</strong> groups" in page and "at least" in page
        assert "Page 1" in page and "Page 1 of" not in page and "Next →" in page
        few = " ".join(client.get("/duplicates?min_mb=1&q=no-such-path").text.split())
        assert "<strong>0</strong> groups" in few


def test_search_and_disk_filters_find_the_same_groups(big):
    """The one-pass subquery finds what asking each group did."""
    cfg, _ = big
    c = db.connect(cfg.db_path)
    try:
        for flt in (queries.GroupFilter(q="album 12", per_page=10**6), queries.GroupFilter(disk="disk3", per_page=10**6),
                    queries.GroupFilter(q="album 1", disk="disk2", per_page=10**6)):
            got = {g["id"] for g in queries.list_groups(c, flt)[0]}
            cond, args = [], []
            if flt.q:
                cond.append("(r.user_path || '/' || f.dir || '/' || f.name) LIKE ?")
                args.append(f"%{flt.q}%")
            if flt.disk:
                cond.append("r.disk = ?")
                args.append(flt.disk)
            want = {r[0] for r in c.execute(
                "SELECT DISTINCT g.id FROM groups g JOIN group_members m ON m.group_id = g.id "
                "JOIN files f ON f.id = m.file_id JOIN roots r ON r.id = f.root_id "
                f"WHERE g.method = 'exact' AND g.wasted > 0 AND {' AND '.join(cond)}", args)}
            assert got == want and got
            flt.match_once(c)
            assert {g["id"] for g in queries.list_groups(c, flt)[0]} == want
    finally:
        c.close()


def test_the_changes_list_reads_the_marks_in_size_order(big):
    cfg, _ = big
    c = db.connect(cfg.db_path)
    try:
        calls = []
        c.set_trace_callback(calls.append)
        rows = changes.marked(c, 20)
        c.set_trace_callback(None)
        sql = next(s for s in calls if "ORDER BY mk.size" in s)
        plan = " | ".join(r[3] for r in c.execute("EXPLAIN QUERY PLAN " + sql))
        assert "marks_size" in plan and "TEMP B-TREE" not in plan, plan
        sizes = [r["size"] for r in rows]
        assert sizes == sorted(sizes, reverse=True) and len(rows) == 20
    finally:
        c.close()
