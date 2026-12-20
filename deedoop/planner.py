"""Planner statistics for the small tables: SQLite knows they are small.

Without statistics SQLite assumes every table holds about a million rows. For
the files, hashes and groups of a big index that is about right, and the
queries on them were tuned with that assumption (indexes chosen, CROSS JOIN
orders, NOT INDEXED). For the small tables it is badly wrong: a join that
should start from a few hundred marks or archives walked every file instead
(PRs 105, 117 and 118 each patched one query by hand).

So deedoop writes statistics for the small tables only, the same on every
index: SQLite then starts from the marks, the archives or the roots on its own,
in the tests as on a real server, and keeps its usual plans for the big tables.
Measured statistics (``ANALYZE``) would also describe the big tables and change
many tuned plans at once (tried 2026-12-07: some scan queries got 2 to 10 times
slower), so nothing runs ``ANALYZE`` or ``PRAGMA optimize``.

Each line: table, index (the table's own name for the primary key of a WITHOUT
ROWID table, None for the row count of a table with no index), and the
``sqlite_stat1`` numbers: rows, then the average rows per distinct value of the
first column, of the first two columns, and so on. The sizes are generous for
a big install. Every table is either here or in DEFAULT_SIZED;
``test_every_table_is_sized`` fails until a new one is placed.
"""

from __future__ import annotations

import sqlite3

STATS: list[tuple[str, str | None, str]] = [
    ("archives", "archives_set", "2000 4"),
    ("marks", "marks_keep", "50000 3"),
    ("marks", "marks_size", "50000 5 1"),
    ("summaries", "sqlite_autoindex_summaries_1", "20 1"),
    ("jobs", None, "5000"),
    ("benchmarks", None, "20"),
    ("notices", None, "50"),
    ("plans", None, "50"),
    ("actions", None, "500"),
    ("reviews", "reviews", "10000 1 1"),
    ("media_reviews", "media_reviews", "5000 1 1"),
    ("scan_dirty", "scan_dirty", "10000 5000 1"),  # the keys a scan touched (dirty.py)
    # Duplicati backups (backups.py): a few sets, a volume per 26 MB of backup,
    # a row per backed-up file (path + SHA-256 nearly unique, sizes repeat)
    ("backup_sets", "sqlite_autoindex_backup_sets_1", "20 1 1"),
    ("backup_volumes", "backup_volumes_set", "100000 20000"),
    ("backup_files", "sqlite_autoindex_backup_files_1", "1000000 200000 1 1"),
    ("backup_files", "backup_files_hash", "1000000 2"),
    ("backup_files", "backup_files_size", "1000000 5 2"),
    # accounts, sessions, throttling, security log and settings: the web database (db.web)
]

DEFAULT_SIZED = frozenset({
    # as big as the index: SQLite's own assumption (about a million rows) fits
    "files", "hashes", "groups", "group_members", "media", "av", "fingerprints", "same_content",
    "sidecar_json", "sidecars", "similar_pairs", "media_pairs", "plan_items", "action_items",
    "scan_log",
    # few rows, but every file query joins it: SQLite must keep starting from the files
    "roots",
})


def install(conn: sqlite3.Connection) -> bool:
    """Write :data:`STATS` into ``sqlite_stat1`` unless it already holds exactly
    them. True when it wrote. Connections opened from now on plan with them;
    this one reloads them too."""
    conn.execute("ANALYZE sqlite_schema")  # makes sqlite_stat1 if missing; changes no rows
    have = sorted((t, i, s) for t, i, s in conn.execute("SELECT tbl, idx, stat FROM sqlite_stat1"))
    want = sorted(STATS, key=lambda r: (r[0], r[1] or "", r[2]))
    if sorted(have, key=lambda r: (r[0], r[1] or "", r[2])) == want:
        return False
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute("DELETE FROM sqlite_stat1")
        conn.executemany("INSERT INTO sqlite_stat1(tbl, idx, stat) VALUES (?, ?, ?)", STATS)
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("ANALYZE sqlite_schema")  # this connection reloads them
    return True


def expected_names(conn: sqlite3.Connection) -> set[tuple[str, str | None]]:
    """(table, index) pairs ``sqlite_stat1`` needs for the small tables of the
    schema as it is: every index, under the table's own name for a WITHOUT
    ROWID primary key, and the table alone when it has no index."""
    out: set[tuple[str, str | None]] = set()
    tables = [r[0] for r in conn.execute(
        "SELECT name FROM sqlite_schema WHERE type = 'table' AND name NOT LIKE 'sqlite_%'")]
    for t in tables:
        if t in DEFAULT_SIZED:
            continue
        rows = conn.execute(f'PRAGMA index_list("{t}")').fetchall()
        if not rows:
            out.add((t, None))
            continue
        without_rowid = conn.execute("SELECT wr FROM pragma_table_list WHERE name = ?", (t,)).fetchone()[0]
        for r in rows:
            name, origin = r[1], r[3]
            out.add((t, t if origin == "pk" and without_rowid else name))
    return out
