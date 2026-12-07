"""Every page and button does work in proportion to what it shows, never to
the size of the index (found 2026-12-07: on a 2M-file index on an array disk,
pages that read the whole index took minutes, and each fix only caught one).

The pages run against a mid-sized synthetic index (tests/bigindex.py) with the
fixed planner statistics (deedoop/planner.py, which sizes the small tables). For each request the test
counts SQLite's own steps, which do not depend on the machine, and reads the
plan of every statement it ran:

- on an index four times as big, a request may do only a little more work
  (GROWTH, FLOOR), and never more than BUDGET steps;
- no statement may walk a whole big table without an index (``SCAN files``).

A request that still does either is listed in KNOWN_SLOW with the reason; the
list only shrinks.
"""

from __future__ import annotations

import contextvars
import re

from deedoop import db, planner
from tests import bigindex
from tests.test_web import make_client

STEP = 100            # SQLite VM steps between two calls of the counter
BUDGET = 400_000      # steps one request may take on the larger index

BIG = {"files", "hashes", "groups", "group_members", "media", "av", "fingerprints", "similar_pairs",
       "media_pairs", "scan_log"}

_work: contextvars.ContextVar[dict | None] = contextvars.ContextVar("work", default=None)


def _watch(conn, stop=None):
    def tick() -> int:
        w = _work.get()
        if w is not None:
            w["steps"] += STEP
        return 1 if stop is not None and stop() else 0

    def trace(sql: str) -> None:
        w = _work.get()
        if w is not None:
            w["sql"].append(sql)
    conn.set_progress_handler(tick, STEP)
    conn.set_trace_callback(trace)


class _Measure:
    """ASGI middleware: the work of each request, in ``app.state.work``."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        w = {"steps": 0, "sql": []}
        scope["app"].state.work = w
        tok = _work.set(w)
        try:
            await self.app(scope, receive, send)
        finally:
            _work.reset(tok)


# What a request does when it is known to read more than it shows: fixed by
# the next PRs of the speed plan (part B), then removed from this list.
_COUNT = "counts every group the filter matches, to show the total"
KNOWN_SLOW: dict[str, str] = {
    "GET /duplicates?method=image": _COUNT,
    "GET /duplicates?category=photo": _COUNT,
    "GET /duplicates?min_mb=40": _COUNT,
    "GET /duplicates?q=album%2012": "searches the path of every member of every group",
    "GET /duplicates?disk=disk3": "looks up the disk of every member of every group",
    "GET /browse/count?loc=share:Photos&q=file_00": "counts every match of a search",
    "POST /review/media/undo": "rebuilds every song and video group",
}


def _requests(ids: dict) -> list[tuple[str, str, dict | None]]:
    g, a, b = ids["group"], *ids["pair"]
    ma, mb = ids["media_pair"]
    gets = [
        "/", "/setup", "/duplicates", "/duplicates?page=5", "/duplicates?method=image",
        "/duplicates?category=photo", "/duplicates?q=album%2012", "/duplicates?disk=disk3",
        "/duplicates?min_mb=40", "/duplicates?archives=1", f"/duplicates?group={g}",
        "/browse", "/browse?loc=share:Photos", "/browse?loc=share:Photos&dir=2012/05",
        "/browse?loc=share:Photos&q=file_00", "/browse?loc=share:Photos&dups=1", "/browse/count?loc=share:Photos&q=file_00",
        f"/file/{ids['file']}", "/review", "/review?kind=media",
        "/review?view=done", "/archives", f"/archives/{ids['archive']}", "/archives/remove?level=exact",
        "/reorganize", "/plans", "/changes", "/same-path", "/log", "/guide/array",
        "/partials/jobbar", "/partials/status", "/partials/resources", "/api/status", "/healthz",
    ]
    posts = [
        ("/marks/group", {"group_id": g, "keep": ids["keep"]}),
        (f"/marks/group/{g}/clear", {}),
        ("/review/decide", {"a": a, "b": b, "decision": "keep_a"}),
        ("/review/undo", {"a": a, "b": b}),
        ("/review/media/decide", {"a": ma, "b": mb, "decision": "keep_a"}),
        ("/review/media/undo", {"a": ma, "b": mb}),
    ]
    return [("GET", p, None) for p in gets] + [("POST", p, d) for p, d in posts]


def _full_scans(conn, sql: str) -> list[str]:
    """Plan lines of ``sql`` that read a whole big table."""
    if not re.match(r"(?is)\s*(select|with|insert|update|delete)", sql):
        return []
    aliases = {}
    for table, alias in re.findall(r"(?i)\b(?:FROM|JOIN)\s+(\w+)(?:\s+(?:AS\s+)?(?!ON\b|USING\b|WHERE\b|JOIN\b|"
                                   r"LEFT\b|CROSS\b|INNER\b|INDEXED\b|NOT\b|GROUP\b|ORDER\b|LIMIT\b)(\w+))?", sql):
        aliases[alias or table] = table
    try:
        plan = [r[3] for r in conn.execute("EXPLAIN QUERY PLAN " + sql)]
    except Exception:  # noqa: BLE001 - a temp table of the request is gone: nothing to judge
        return []
    out = []
    for line in plan:
        m = re.match(r"SCAN (\w+)", line)
        if m and aliases.get(m.group(1), m.group(1)) in BIG and " USING " not in line:
            out.append(line)
    return out


SMALL, LARGE = 15_000, 60_000   # files in the two indexes: four times as many
GROWTH = 0.25                   # extra work allowed on the larger index, as a share of the work on the smaller
FLOOR = 5_000                   # extra steps always allowed (a few more rows either way)


def _index(tmp, n: int):
    from deedoop.config import AppConfig

    mnt = tmp / "mnt"
    for d in range(1, 7):
        for s in bigindex.SHARES:
            (mnt / f"disk{d}" / s).mkdir(parents=True)
    for s in bigindex.SHARES:
        (mnt / "user" / s).mkdir(parents=True)
    cfg = AppConfig(config_dir=tmp / "config", mnt=mnt)
    db.init(cfg.db_path)
    return cfg, bigindex.build(cfg.db_path, n)


def _measure(cfg, ids: dict, monkeypatch) -> dict[str, tuple[int, list[str]]]:
    """Steps and whole-table reads of each request, by request."""
    monkeypatch.setattr(db, "watch", _watch)
    client = make_client(cfg)
    client.app.add_middleware(_Measure)
    out = {}
    with client:
        check = db.connect(cfg.db_path)
        try:
            for method, path, data in _requests(ids):
                r = client.get(path) if method == "GET" else client.post(path, data=data, follow_redirects=False)
                assert r.status_code in (200, 303), (path, r.status_code)
                w = client.app.state.work
                key = f"{method} {path.split('?')[0] if method == 'POST' else _generic(path, ids)}"
                out[key] = (w["steps"], sorted({s for sql in w["sql"] for s in _full_scans(check, sql)}))
        finally:
            check.close()
    return out


def _generic(path: str, ids: dict) -> str:
    """The same request on both indexes under one name (their ids differ)."""
    for name in ("group", "file", "archive"):
        path = re.sub(rf"\b{ids[name]}\b", f"<{name}>", path)
    return path


def test_every_table_is_sized(conn):
    """A new table or index of a small table needs its line in planner.STATS;
    a table as big as the index goes in planner.DEFAULT_SIZED instead."""
    have = {(t, i) for t, i, _ in conn.execute("SELECT tbl, idx, stat FROM sqlite_stat1")}
    want = planner.expected_names(conn)
    assert want - have == set(), "add these to planner.STATS (or the table to DEFAULT_SIZED)"
    assert have - want == set(), "remove these from planner.STATS"
    assert not {t for t, _ in have} & planner.DEFAULT_SIZED


def test_small_tables_lead_their_joins(conn):
    """The joins that walked every file before PRs 105, 117 and 118 start from
    the small table with plain JOINs, no hint needed."""
    for sql in (
        "SELECT COUNT(*), SUM(f.size) FROM marks mk JOIN files f ON f.id = mk.file_id "
        "WHERE f.state = 'present' AND f.container_id = 0",
        "SELECT COUNT(DISTINCT a.takeout_set) FROM archives a JOIN files f ON f.id = a.file_id "
        "WHERE a.takeout_set IS NOT NULL AND f.state = 'present'",
    ):
        plan = " | ".join(r[3] for r in conn.execute("EXPLAIN QUERY PLAN " + sql))
        assert "files_size" not in plan and "SCAN f" not in plan, plan


def test_statistics_are_written_once(unraid):
    c = db.connect(unraid.db_path)
    try:
        assert planner.install(c) is False  # db.init wrote them already
        c.execute("UPDATE sqlite_stat1 SET stat = '1 1' WHERE idx = 'marks_keep'")
        assert planner.install(c) is True
        assert c.execute("SELECT stat FROM sqlite_stat1 WHERE idx = 'marks_keep'").fetchone()[0] != "1 1"
    finally:
        c.close()


def test_pages_do_work_in_proportion_to_what_they_show(tmp_path, monkeypatch):
    small = _measure(*_index(tmp_path / "small", SMALL), monkeypatch)
    large = _measure(*_index(tmp_path / "large", LARGE), monkeypatch)
    over, report, fixed = [], [], []
    for key, (steps, scans) in large.items():
        before = small.get(key, (0, []))[0]
        grows = steps - before > max(FLOOR, GROWTH * before)
        line = f"{before:>10,} {steps:>10,} {'grows' if grows else '     '}  {key}  {'; '.join(scans)}"
        report.append(line)
        slow = grows or steps > BUDGET or bool(scans)
        if slow and key not in KNOWN_SLOW:
            over.append(line)
        if not slow and key in KNOWN_SLOW:
            fixed.append(key)
    print("\n".join(report))
    assert not over, "requests whose work grows with the index (steps on 15k files, on 60k files):\n" + "\n".join(over)
    assert not fixed, f"no longer slow, remove from KNOWN_SLOW: {fixed}"
