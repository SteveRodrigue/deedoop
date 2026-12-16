"""The order of the Review queue (similar photos and re-encoded songs and videos).

The queue shows one pair at a time and asks the database for the next two, so
an order must be read from an index and stop early: sorting every pair on each
key press took about three seconds on 300,000 pairs. Each pair table carries
its sort keys, filled when the pairs are rebuilt at the end of a scan (and once
by the migration), with one index per order:

- ``sort_size``: the larger of the two files, the space a decision frees;
- ``sort_name`` and ``sort_folder``: the left file's name and folder;
- ``sort_date``: the left file's date taken (photos) or modified (all files).

The keys describe the files as of the last scan, like the pairs themselves.

Only pairs that Review can show carry keys. A similar-photo pair with a file
inside an archive only feeds the archive coverage report: its keys stay NULL,
and the photo pairs' sort indexes hold only keyed pairs (``KEYED``). Keys on
every pair made the pairs 7.3 GB of a large 12.7 GB index (2026-12-15): about
18M pairs, 3.75M of them shown, each with its name and folder three times.
"""

from __future__ import annotations

import sqlite3

# Orders offered in the Review tab, in menu order. "close" is each kind's own
# closeness order (similar.queue and media_similar.queue).
SORTS: dict[str, str] = {
    "close": "Closest match first",
    "large": "Largest first",
    "small": "Smallest first",
    "name": "Name, A to Z",
    "folder": "Folder, A to Z",
    "new": "Newest first",
    "old": "Oldest first",
}
DEFAULT = "close"

# (index suffix, ORDER BY). Ascending and descending use the same index read
# backwards, so each ORDER BY is the exact reverse of the other's terms.
_ORDERS: dict[str, tuple[str, str]] = {
    "large": ("size", "{p}.sort_size DESC, {p}.a, {p}.b"),
    "small": ("size", "{p}.sort_size, {p}.a DESC, {p}.b DESC"),
    "name": ("name", "{p}.sort_name COLLATE NOCASE, {p}.a, {p}.b"),
    "folder": ("folder", "{p}.sort_folder COLLATE NOCASE, {p}.sort_name COLLATE NOCASE, {p}.a, {p}.b"),
    "new": ("date", "{p}.sort_date DESC, {p}.a, {p}.b"),
    "old": ("date", "{p}.sort_date, {p}.a DESC, {p}.b DESC"),
}


def valid(sort: object) -> str:
    """A sort name from our own list, else the default (SC7: never the posted text)."""
    return next((k for k in SORTS if k == sort), DEFAULT)


def order(sort: str, table: str, alias: str) -> tuple[str, str] | None:
    """(index name, ORDER BY) for ``sort`` on ``table`` (similar_pairs or
    media_pairs), or None for the closeness order. Both are built from our own
    constants only, never from request text (SC2)."""
    entry = _ORDERS.get(valid(sort))
    if entry is None:
        return None
    suffix, by = entry
    return f"{prefix(table)}_{suffix}", by.format(p=alias)


# The condition of the photo pairs' sort indexes. A query that reads one says it
# too (``similar.queue``), or SQLite may not use the index.
KEYED = "sort_size IS NOT NULL"


# Index names of a pair table. The similar-photo pairs' indexes were renamed
# when the lean table came in (db._lean_pairs): the old names stay with the
# old table, set aside rather than dropped (a drop cannot be paced).
_PREFIX = {"similar_pairs": "sp"}


def prefix(table: str) -> str:
    return _PREFIX.get(table, table)


def index_sql(table: str, keyed_only: bool = False, name: str | None = None) -> str:
    """The sort indexes of a pair table; ``keyed_only``: of its keyed pairs only.
    ``name``: the names' prefix, when not the table's own (old upgrades)."""
    where = f" WHERE {KEYED}" if keyed_only else ""
    n = name or prefix(table)
    return (f"CREATE INDEX IF NOT EXISTS {n}_size ON {table}(sort_size DESC, a, b){where};\n"
            f"CREATE INDEX IF NOT EXISTS {n}_name ON {table}(sort_name COLLATE NOCASE, a, b){where};\n"
            f"CREATE INDEX IF NOT EXISTS {n}_folder ON {table}"
            f"(sort_folder COLLATE NOCASE, sort_name COLLATE NOCASE, a, b){where};\n"
            f"CREATE INDEX IF NOT EXISTS {n}_date ON {table}(sort_date DESC, a, b){where};\n")


# One pass over the pairs, filling every key. Photos sort by date taken when
# the camera recorded one, else by the file's date. Only pairs of two loose
# photos, the ones Review shows (similar.PAIRS_WITH_DECISION).
FILL_SIMILAR = """
    UPDATE similar_pairs SET
        sort_size = MAX(fa.size, fb.size),
        sort_name = fa.name,
        sort_folder = r.user_path || '/' || fa.dir,
        sort_date = COALESCE(ma.taken_at, datetime(fa.mtime_ns / 1000000000, 'unixepoch'))
    FROM files fa JOIN roots r ON r.id = fa.root_id
    LEFT JOIN media ma ON ma.file_id = fa.id, files fb
    WHERE fa.id = similar_pairs.a AND fb.id = similar_pairs.b AND fa.container_id = 0 AND fb.container_id = 0
"""

FILL_MEDIA = """
    UPDATE media_pairs SET
        sort_size = MAX(fa.size, fb.size),
        sort_name = fa.name,
        sort_folder = r.user_path || '/' || fa.dir,
        sort_date = datetime(fa.mtime_ns / 1000000000, 'unixepoch')
    FROM files fa JOIN roots r ON r.id = fa.root_id, files fb
    WHERE fa.id = media_pairs.a AND fb.id = media_pairs.b
"""


def fill(conn: sqlite3.Connection, table: str, new_only: bool = False) -> None:
    """Work out the sort keys after the pairs were rebuilt (inside the same
    transaction). ``new_only``: only pairs that have none yet (just added), so
    the pairs already there are not written again."""
    sql = FILL_SIMILAR if table == "similar_pairs" else FILL_MEDIA
    conn.execute(sql + (f" AND {table}.sort_size IS NULL" if new_only else ""))
