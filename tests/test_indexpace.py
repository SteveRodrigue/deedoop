"""Every heavy task on the index is gentle on the server (Steve, 2026-12-16:
the 0.46.0 upgrade copied 7 GB of pairs at full speed and his whole server
stopped answering). Connections opened for work are paced, even inside one
long statement; only the web pages' own connections are not."""

import re
from pathlib import Path

from deedoop import db, indexpace, pace

ROOT = Path(__file__).resolve().parents[1] / "deedoop"


class FakeBudget(pace.Bucket):
    def __init__(self):
        super().__init__(1)
        self.spent = 0

    def spend(self, n, files=0, rate=None):
        self.spent += n


def _fake_io(monkeypatch, step=1_000_000):
    seen = [0]

    def io(tid):
        seen[0] += step
        return seen[0]
    monkeypatch.setattr(indexpace, "_io_so_far", io)
    monkeypatch.setattr(indexpace, "CHECK_SECONDS", 0)


def test_work_connections_are_paced_and_pages_are_not(unraid):
    c = db.connect(unraid.db_path)
    assert c._deedoop_paced == unraid.db_path
    db.watch(c, stop=lambda: False)  # a job's stop check keeps the pacing
    assert c._deedoop_paced == unraid.db_path
    c.close()
    pool = db.Pool(unraid.db_path)
    p = pool.get()
    assert p._deedoop_paced is None
    assert db.web(p)._deedoop_paced is None
    pool.close()


def test_a_long_statement_pays_while_it_runs(unraid, monkeypatch):
    """One CREATE INDEX or DROP-sized statement is paid for in the middle,
    not only between statements."""
    indexpace.reset()
    budget = FakeBudget()
    monkeypatch.setattr(indexpace, "_make_budget", lambda path: budget)
    _fake_io(monkeypatch)
    c = db.connect(unraid.db_path)
    c.execute("CREATE TABLE t(x)")
    c.execute("WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < 200000) "
              "INSERT INTO t SELECT randomblob(16) FROM n")
    before = budget.spent
    c.execute("CREATE INDEX t_x ON t(x)")
    assert budget.spent > before + 1_000_000  # the handler ran inside the statement, more than once
    c.close()
    indexpace.reset()


def test_the_budget_waits_when_spent():
    clock = [0.0]
    slept = []
    b = pace.Bucket(10_000_000, burst=0.0, clock=lambda: clock[0], sleep=lambda s: (slept.append(s), clock.__setitem__(0, clock[0] + s)))
    b.spend(20_000_000)
    assert abs(sum(slept) - 2.0) < 1e-6  # 20 MB at 10 MB/s: two seconds


def test_writes_count_twice(tmp_path, monkeypatch):
    f = tmp_path / "io"
    f.write_text("rchar: 1\nwchar: 1\nread_bytes: 100\nwrite_bytes: 50\ncancelled_write_bytes: 10\n")
    real = Path.read_text
    monkeypatch.setattr(Path, "read_text", lambda self, *a, **k: real(f) if str(self).endswith("/io") else real(self, *a, **k))
    assert indexpace._io_so_far(1) == 100 + 2 * 40


def test_the_target_follows_setup_even_at_full_speed():
    indexpace.set_target({"scan_pace": "full", "busy_target_pct": 30})
    assert indexpace._target == 30
    indexpace.set_target({})
    assert indexpace._target == pace.DEFAULT_BUSY_PCT


def test_nothing_turns_the_pacing_off():
    """The guard: only db.py opens unpaced connections (the web pages' pool and
    its side connection) or replaces a connection's progress handler."""
    for f in ROOT.rglob("*.py"):
        text = f.read_text()
        if f.name in ("db.py",):
            assert len(re.findall(r"paced=False", text)) == 2, "only the pages' pool and side connection"
            continue
        assert "paced=False" not in text, f"{f}: work connections are always paced (indexpace.py)"
        assert "set_progress_handler" not in text, f"{f}: replaces the pacing handler; use db.watch"
        assert "sqlite3.connect(" not in text, f"{f}: open the index with db.connect"
