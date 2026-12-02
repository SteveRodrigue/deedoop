"""Opening archives: the save after each archive, and progress that never says
100% while work is left (Steve's disk1 sat at "100.0%, about 0 s left" on the
last Takeout zip while it was saved: the save read the whole files table)."""

import re
import time

from deedoop import archive_index, changes, db, queries
from deedoop.archive_index import live_coverage, refresh_coverage
from deedoop.control import Status, progress_view, running_pct
from tests.conftest import scan
from tests.test_archives import takeout  # noqa: F401 - a fixture


def _plans(conn, statements):
    """The query plan of every statement that looks for archive members."""
    out = {}
    for sql in statements:
        if "container_id" not in sql or sql.lstrip().upper().startswith(("CREATE", "EXPLAIN")):
            continue
        out[sql] = [r[3] for r in conn.execute("EXPLAIN QUERY PLAN " + sql)]
    return out


def _full_reads(plans):
    # "SCAN files", "SCAN m USING COVERING INDEX files_root_state": the whole table, once
    # per archive (or once per member for the NOT EXISTS). Constant rows are fine.
    return {sql: p for sql, p in plans.items() if any(re.match(r"SCAN (files|m|c)\b", line) for line in p)}


def test_archive_member_lookups_use_the_members_index(unraid, conn, takeout):  # noqa: F811
    scan(unraid)
    seen: list[str] = []
    conn.set_trace_callback(seen.append)  # the SQL with its values filled in
    row = conn.execute(
        """SELECT f.*, r.disk, r.path AS root_path, r.user_path, r.id AS root_id FROM files f
           JOIN roots r ON r.id = f.root_id WHERE f.name = 'laptop.tar.gz'""").fetchone()
    archive_index.store_archive(conn, row, [], 1, None)  # the save: drops the members first
    refresh_coverage(conn, 10)
    live_coverage(conn, row["id"], 10)
    queries.archive_members(conn, queries.archive_parts(conn, row["id"]), 10)
    with db.Tx(conn):
        changes._set_members_state(conn, row["id"], "present")
    conn.set_trace_callback(None)
    plans = _plans(conn, seen)
    assert len(plans) >= 5
    assert _full_reads(plans) == {}


def test_nested_members_are_still_found(unraid, conn, takeout):  # noqa: F811
    # The rewritten member query finds what the old one did: members of the
    # archive and of the archives inside it, and not those inner archives.
    scan(unraid)
    aid = conn.execute("SELECT id FROM files WHERE name = 'laptop.tar.gz'").fetchone()[0]
    cov = live_coverage(conn, aid, None)
    assert sorted(r["name"] for r in cov["rows"]) == ["a.jpg", "e.bin", "report.pdf"]
    rows = queries.archive_members(conn, queries.archive_parts(conn, aid))
    assert sorted(r["name"] for r in rows) == ["a.jpg", "e.bin", "report.pdf"]
    with db.Tx(conn):
        changes._set_members_state(conn, aid, "gone")
    states = dict(conn.execute(
        "SELECT name, state FROM files WHERE name IN ('a.jpg', 'e.bin', 'report.pdf', 'inner.zip') "
        "AND container_id != 0"))
    assert set(states.values()) == {"gone"} and set(states) == {"a.jpg", "e.bin", "report.pdf", "inner.zip"}


def test_an_archive_being_saved_says_so_and_is_not_at_100_percent(unraid, conn, monkeypatch):
    from tests.conftest import write
    from tests.test_archives import make_zip

    write(unraid.mnt / "disk1/Photos/last.zip", make_zip({"x.txt": b"hello" * 1000}))
    db.set_settings(conn, {"shares": ["Photos"], "archives_everywhere": True})
    real, seen = archive_index._store_patiently, []

    def watch(conn_, row, members, run_id, error, st, path):
        snap = st.snapshot()
        d = snap["disks"]["disk1"]
        assert d["done_bytes"] == d["todo_bytes"]  # every byte of the last archive is read
        v = progress_view({**snap, "active": snap.get("active", 0) + 3600}, time.time())
        seen.append((d["state"], v["disks"]["disk1"]["pct"]))
        return real(conn_, row, members, run_id, error, st, path)

    monkeypatch.setattr(archive_index, "_store_patiently", watch)
    scan(unraid)
    assert seen == [("saving to the index", 99.9)]


def test_running_progress_rounds_down_and_stops_at_99_9():
    assert running_pct(999_960, 1_000_000) == 99.9  # round() said 100.0
    assert running_pct(1_000_000, 1_000_000) == 99.9  # counted, but the phase still runs
    assert running_pct(1, 3) == 33.3 and running_pct(2, 3) == 66.6
    assert running_pct(0, 0) == 0.0


def test_no_about_0_s_left_while_the_phase_runs(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    st = Status()
    st.reset(job=1, type="scan", phase="starting")
    st.set(per_disk=True, plan=["walk", "archives", "group"], phase="walk")
    st.disk("disk1", pos=1)
    st.disk_phase("disk1", "archives", todo_bytes=906_800_000_000)
    clock[0] += 29 * 3600
    st.disk("disk1", done_bytes=906_800_000_000 - 20_000, state="saving to the index")
    v = progress_view(st.snapshot(), clock[0])["disks"]["disk1"]
    assert v["pct"] == 99.9 and v["eta"] == "finishing"
