"""Review queue order (review_sort.py): every order reads an index and stops
early, "later" pairs stay at the end, and the choice is remembered."""

import pytest

from deedoop import db, media_similar, review_sort, similar

# (name, folder, size, date taken) per file; pairs join consecutive ids.
FILES = [
    ("b.jpg", "2019", 300, "2019-05-01 10:00:00"),
    ("Z.jpg", "2019", 100, None),
    ("a.jpg", "trip", 50, "2021-01-01 09:00:00"),
    ("c.jpg", "trip", 900, "2018-03-03 08:00:00"),
    ("C.jpg", "alpha", 10, "2020-07-07 07:00:00"),
    ("d.jpg", "alpha", 20, "2017-01-01 00:00:00"),
]
PAIRS = [(1, 2), (3, 4), (5, 6)]
MTIME = 1_600_000_000 * 10**9  # 2020-09-13, the date of files without a date taken


def _index(conn, kind="photo"):
    conn.execute("INSERT INTO roots(id, path, disk, user_path, created_at) "
                 "VALUES (1, '/mnt/disk1/Photos', 'disk1', '/mnt/user/Photos', 0)")
    for i, (name, folder, size, taken) in enumerate(FILES, start=1):
        conn.execute("INSERT INTO files(id, root_id, dir, name, size, mtime_ns, dev, inode, nlink, ext, last_seen_run) "
                     "VALUES (?, 1, ?, ?, ?, ?, 1, ?, 1, 'jpg', 1)", (i, folder, name, size, MTIME, i))
        conn.execute("INSERT INTO hashes VALUES (?, 'img_exact', ?)", (i, bytes([i]) * 16))
        conn.execute("INSERT INTO hashes VALUES (?, 'mkey', ?)", (i, bytes([i]) * 16))
        if taken:
            conn.execute("INSERT INTO media(file_id, taken_at, extracted_at) VALUES (?, ?, 0)", (i, taken))
    with db.Tx(conn):
        if kind == "photo":
            conn.executemany("INSERT INTO similar_pairs(a, b, pdist, ddist) VALUES (?, ?, ?, 0)",
                             [(a, b, n) for n, (a, b) in enumerate(PAIRS)])
            review_sort.fill(conn, "similar_pairs")
        else:
            conn.executemany("INSERT INTO media_pairs(a, b, kind, score) VALUES (?, ?, 'audio', ?)",
                             [(a, b, 0.99 - n / 100) for n, (a, b) in enumerate(PAIRS)])
            review_sort.fill(conn, "media_pairs")


def _order(rows):
    return [(r["a"], r["b"]) for r in rows]


EXPECTED = {
    "close": [(1, 2), (3, 4), (5, 6)],
    "large": [(3, 4), (1, 2), (5, 6)],    # larger file: 900, 300, 20
    "small": [(5, 6), (1, 2), (3, 4)],
    "name": [(3, 4), (1, 2), (5, 6)],     # left name, any case: a, b, C
    "folder": [(1, 2), (5, 6), (3, 4)],   # /…/2019, /…/alpha, /…/trip
}


@pytest.mark.parametrize("sort", list(EXPECTED))
def test_photo_queue_follows_the_order(conn, sort):
    _index(conn)
    assert _order(similar.queue(conn, 8, sort=sort)) == EXPECTED[sort]


def test_photo_dates_use_date_taken_else_the_file_date(conn):
    _index(conn)
    # left files: b.jpg 2019 taken, a.jpg 2021 taken, C.jpg 2020-07 taken
    assert _order(similar.queue(conn, 8, sort="new")) == [(3, 4), (5, 6), (1, 2)]
    assert _order(similar.queue(conn, 8, sort="old")) == [(1, 2), (5, 6), (3, 4)]
    conn.execute("DELETE FROM media WHERE file_id = 1")
    with db.Tx(conn):
        review_sort.fill(conn, "similar_pairs")
    assert conn.execute("SELECT sort_date FROM similar_pairs WHERE a = 1").fetchone()[0] == "2020-09-13 12:26:40"


@pytest.mark.parametrize("sort", list(EXPECTED) + ["new", "old"])
def test_media_queue_follows_the_order(conn, sort):
    _index(conn, kind="media")
    got = _order(media_similar.queue(conn, sort=sort))
    if sort in EXPECTED:
        assert got == EXPECTED[sort]
    else:  # songs and videos sort by the file's date, the same for all three here
        assert sorted(got) == PAIRS


def test_later_pairs_stay_at_the_end_in_any_order(conn):
    _index(conn)
    assert similar.decide(conn, 3, 4, "later")
    assert similar.decide(conn, 1, 2, "keep_a")
    assert _order(similar.queue(conn, 8, sort="large")) == [(5, 6), (3, 4)]
    assert _order(similar.queue(conn, 8, sort="large", limit=1)) == [(5, 6)]


@pytest.mark.parametrize("table,alias", [("similar_pairs", "sp"), ("media_pairs", "mp")])
def test_every_order_reads_an_index(conn, table, alias):
    """No order sorts every pair: on 300,000 pairs that took about 3 s a pair."""
    mod = similar if table == "similar_pairs" else media_similar
    for sort in review_sort.SORTS:
        chosen = review_sort.order(sort, table, alias)
        if chosen is None:
            continue
        index, by = chosen
        sql = mod.PAIRS_WITH_DECISION.replace(f"FROM {table} {alias}", f"FROM {table} {alias} INDEXED BY {index}")
        if mod is similar:  # as similar.queue: its sort indexes hold the keyed pairs only
            sql += f" AND {alias}.{review_sort.KEYED}"
        plan = " | ".join(r[3] for r in conn.execute(f"EXPLAIN QUERY PLAN {sql} AND rv.decision IS NULL ORDER BY {by} LIMIT 2",
                                                     {"t": 8} if mod is similar else ()))
        assert f"USING INDEX {index}" in plan and "TEMP B-TREE" not in plan, (sort, plan)


def test_unknown_sort_falls_back_to_closest():
    assert review_sort.valid("size; DROP TABLE files") == "close"
    assert review_sort.order("nope", "similar_pairs", "sp") is None


def test_migration_fills_keys_of_existing_pairs(unraid):
    """An index from before sorting gets its pairs' keys and indexes once."""
    c = db.connect(unraid.db_path)
    for t in ("similar_pairs", "media_pairs"):
        for suffix in ("size", "name", "folder", "date"):
            c.execute(f"DROP INDEX {db.review_sort.prefix(t)}_{suffix}")
        for col in ("sort_size", "sort_name", "sort_folder", "sort_date"):
            c.execute(f"ALTER TABLE {t} DROP COLUMN {col}")
    c.execute("ALTER TABLE archives DROP COLUMN unstored")  # later upgrades
    c.execute("ALTER TABLE archives DROP COLUMN resume_at")
    c.execute("DROP INDEX marks_size")  # later upgrade
    c.execute("ALTER TABLE marks DROP COLUMN size")
    version = next(i for i, m in enumerate(db.MIGRATIONS) if getattr(m, "name", "") == "review_sort")  # just before
    c.execute(f"PRAGMA user_version={version}")
    c.execute("INSERT INTO roots(id, path, disk, user_path, created_at) VALUES (1, '/mnt/disk1/P', 'disk1', '/mnt/user/P', 0)")
    for i in (1, 2):
        c.execute("INSERT INTO files(id, root_id, dir, name, size, mtime_ns, dev, inode, nlink, ext, last_seen_run) "
                  "VALUES (?, 1, 'x', ?, ?, 0, 1, ?, 1, 'jpg', 1)", (i, f"{i}.jpg", i * 100, i))
    c.execute("INSERT INTO similar_pairs(a, b, pdist, ddist) VALUES (1, 2, 0, 0)")
    c.execute("INSERT INTO media_pairs(a, b, kind, score) VALUES (1, 2, 'audio', 1)")
    c.close()
    db.init(unraid.db_path)
    c = db.connect(unraid.db_path)
    for t in ("similar_pairs", "media_pairs"):
        r = c.execute(f"SELECT sort_size, sort_name, sort_folder FROM {t}").fetchone()
        assert tuple(r) == (200, "1.jpg", "/mnt/user/P/x")
        assert c.execute(f"SELECT 1 FROM sqlite_master WHERE name = '{review_sort.prefix(t)}_size'").fetchone()
    c.close()


def test_sort_is_remembered_per_kind_and_never_echoed(unraid, conn):
    from tests.test_web import make_client

    _index(conn)
    with make_client(unraid) as client:
        r = client.get("/review")
        assert 'action="/review/sort"' in r.text and '<option value="close" selected>' in r.text
        assert 'data-key="r"' in r.text  # keyboard review is unchanged
        r = client.post("/review/sort", data={"sort": "large"}, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"].startswith("/review?msg=")
        s = db.get_settings(conn)
        assert (s["review_sort"], s["review_media_sort"]) == ("large", "close")
        r = client.get("/review")
        assert '<option value="large" selected>' in r.text and "c.jpg" in r.text.split('data-review')[1][:4000]
        r = client.post("/review/sort", data={"sort": "name", "kind": "media"}, follow_redirects=False)
        assert r.headers["location"].startswith("/review?kind=media&msg=")
        assert db.get_settings(conn)["review_media_sort"] == "name"
        assert '<option value="name" selected>' in client.get("/review?kind=media").text
        # SC7: the setting and the redirect only ever hold a name from our list
        bad = client.post("/review/sort", data={"sort": "x\r\nLocation: //evil"}, follow_redirects=False)
        assert "evil" not in bad.headers["location"] and db.get_settings(conn)["review_sort"] == "close"
        # the order only applies to the queue; Reviewed stays latest first
        assert 'action="/review/sort"' not in client.get("/review?view=decided").text


def test_sorting_needs_sign_in(unraid, conn):
    from tests.test_web import make_client

    with make_client(unraid, signed_in=False) as client:
        r = client.post("/review/sort", data={"sort": "large"}, headers={"accept": "text/html"},
                        follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"].startswith("/login")
    assert db.get_settings(conn)["review_sort"] == "close"
