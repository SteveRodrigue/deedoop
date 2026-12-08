"""Browse on a big index: the page answers at once and the rest comes a page
at a time (found live: switching to Browse took seconds on ~2M files)."""

import re

from deedoop import db, queries, totals
from tests.test_web import make_client


def _root(c, disk: str, share: str = "Photos") -> int:
    return c.execute("INSERT INTO roots(path, disk, share, user_path, created_at) VALUES (?, ?, ?, ?, 0)",
                     (f"/mnt/{disk}/{share}", disk, share, f"/mnt/user/{share}")).lastrowid


def _file(c, root: int, d: str, name: str, ext: str = "jpg", state: str = "present") -> int:
    return c.execute("INSERT INTO files(root_id, dir, name, size, mtime_ns, dev, inode, nlink, ext, last_seen_run, "
                     "state) VALUES (?, ?, ?, 1, 0, 1, abs(random()), 1, ?, 1, ?)",
                     (root, d, name, ext, state)).lastrowid


def _all_pages(c, flt):
    seen, after, skip = [], None, 0
    for _ in range(100):
        res = queries.browse(c, flt, after, skip)
        seen += [(f["dir"], f["name"], f["disk"]) for f in res["files"]]
        nxt = res["next"]
        if not nxt:
            return seen
        after = (nxt["after_dir"], nxt["after_name"], nxt["after_root"]) if "after_dir" in nxt else None
        skip = nxt.get("skip", 0)
    raise AssertionError("never reached the last page")


def test_pages_follow_on_across_disks_without_repeats(conn):
    """A share spread over disks, the same path on two of them, pages of 3:
    every file once, in folder and name order, like one big sorted list."""
    r1, r2, r3 = _root(conn, "disk1"), _root(conn, "disk2"), _root(conn, "disk3")
    want = []
    for i in range(10):
        for r, disk in ((r1, "disk1"), (r2, "disk2"), (r3, "disk3")):
            if (i + r) % 2 or i == 4:   # some on one disk only, 2014/n4 on all three
                _file(conn, r, "2014", f"n{i}")
                want.append(("2014", f"n{i}", disk))
    _file(conn, r1, "2014", "gone", state="gone")
    _file(conn, r1, "2014 b", "sibling")           # a sibling folder, not inside 2014
    _file(conn, r2, "2014/sub", "deeper")
    want.sort()
    folder = queries.BrowseFilter(loc="share:Photos", dir="2014", per_page=3)
    assert _all_pages(conn, folder) == want
    search = queries.BrowseFilter(loc="share:Photos", dir="2014", kind="image", per_page=3)
    assert _all_pages(conn, search) == sorted(want + [("2014/sub", "deeper", "disk2")])
    assert queries.browse_count(conn, folder) == (len(want), False)
    assert queries.browse_count(conn, search) == (len(want) + 1, False)
    assert queries.browse_count(conn, search, cap=5) == (5, True)


def test_folder_pages_read_the_folder_not_the_whole_disk(conn):
    """files_root_state (root, state, container, size) looks like the better
    index to SQLite, but walks every file of the disk: 0.7 s a query on 2M files."""
    r = _root(conn, "disk1")
    for i in range(50):
        _file(conn, r, f"d{i % 5}", f"n{i}")
    sqls = []
    conn.set_trace_callback(sqls.append)
    queries.browse(conn, queries.BrowseFilter(loc="share:Photos", dir="d1"))
    queries.browse(conn, queries.BrowseFilter(loc="share:Photos", dir="d1", kind="image"))
    queries.browse_count(conn, queries.BrowseFilter(loc="share:Photos", dir="d1"))
    queries.browse_count(conn, queries.BrowseFilter(loc="share:Photos", dir="d1", q="n"))
    conn.set_trace_callback(None)
    listings = [s for s in sqls if "FROM files f" in s and "f.dir" in s]
    assert len(listings) >= 4
    for sql in listings:
        plan = " ".join(row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + sql))
        assert "files_root_state" not in plan and "SCAN f" not in plan, plan


def test_music_lists_each_artist_once(conn):
    """GROUP BY name meant files.name: one "artist" per song (43 MB page on 200k songs)."""
    r = _root(conn, "disk1", "Music")
    for i in range(6):
        fid = _file(conn, r, "Lanterns", f"{i}.flac", "flac")
        conn.execute("INSERT INTO av(file_id, kind, artist, album, probed_at) VALUES (?, 'audio', ?, 'A', 0)",
                     (fid, "Lanterns" if i < 4 else "Tidewater"))
    for dir_ in ("Lanterns", ""):   # a folder counts live, the share reads the saved totals
        m = queries.music(conn, queries.BrowseFilter(loc="share:Music", dir=dir_), queries.music_totals(conn))
        assert [(a["name"], a["tracks"], a["albums"]) for a in m["artists"]] == [("Lanterns", 4, 1), ("Tidewater", 2, 1)]


def _song(c, root: int, d: str, name: str, artist: str | None, album: str | None, album_artist: str | None = None,
          seconds: int = 100) -> int:
    fid = _file(c, root, d, name, "flac")
    c.execute("INSERT INTO av(file_id, kind, artist, album, album_artist, duration, probed_at) "
              "VALUES (?, 'audio', ?, ?, ?, ?, 0)", (fid, artist, album, album_artist, seconds))
    return fid


def test_music_view_of_a_share_reads_the_artists_a_job_saved(unraid, conn, monkeypatch):
    """Found live (0.42.0, Browse "still unresponsive"): the music view of a
    share counted every song on each visit: 400 s on a cold simulated array
    disk for 460,000 songs, and 195 s for one artist's page."""
    r1, r2 = _root(conn, "disk1", "Music"), _root(conn, "disk2", "Music")
    _song(conn, r1, "Lanterns/One", "1.flac", "Lanterns", "One")
    _song(conn, r2, "Lanterns/One", "2.flac", "Lanterns", "One")       # the same album on another disk
    _song(conn, r2, "Lanterns/Two", "1.flac", "Guest", "Two", album_artist="Lanterns")
    _song(conn, r1, "misc", "x.flac", None, None)

    def counted(*_a, **_k):
        raise AssertionError("the music view counted every song")

    real = queries.music_totals
    monkeypatch.setattr(queries, "music_totals", counted)
    with make_client(unraid) as client:
        page = client.get("/browse?loc=share:Music&view=music").text
        assert "The artists fill in at the end of the next scan" in page
        monkeypatch.setattr(queries, "music_totals", real)
        totals.refresh(conn, "scan", None, ["music"])
        monkeypatch.setattr(queries, "music_totals", counted)
        page = client.get("/browse?loc=share:Music&view=music").text
        assert "The artists fill in" not in page
        assert re.search(r"Lanterns</a>\s*<div[^>]*>2 albums · 3 tracks", page), page
        assert "(no artist)" in page
        sqls = []
        conn.set_trace_callback(sqls.append)
        page = client.get("/browse?loc=share:Music&view=music&artist=Lanterns").text
        conn.set_trace_callback(None)
        assert page.count('href="/file/') == 3
    assert "music" in totals.COMPUTES


def test_an_artist_and_a_date_are_read_through_their_indexes(conn):
    """One artist's songs come from av_artist, a year's or a camera's photos
    from the photo details in date order: never every file of the share."""
    r = _root(conn, "disk1")
    for i in range(30):
        fid = _file(conn, r, f"d{i % 3}", f"p{i}")
        conn.execute("INSERT INTO media(file_id, taken_at, camera, extracted_at) VALUES (?, ?, ?, 0)",
                     (fid, None if i % 7 == 0 else f"{2000 + i % 4}-01-0{1 + i % 9} 10:00:00",
                      "Pixel" if i % 2 else "Nikon"))
    m = _root(conn, "disk1", "Music")
    for i in range(10):
        _song(conn, m, "a", f"{i}.flac", "Lanterns" if i % 2 else "Tidewater", "One")
    sqls = []
    conn.set_trace_callback(sqls.append)
    pages = {}
    for flt in (queries.BrowseFilter(loc="share:Photos", year="2001", per_page=4),
                queries.BrowseFilter(loc="share:Photos", camera="Pixel", per_page=4),
                queries.BrowseFilter(loc="share:Photos", camera="Nikon", year="2002", per_page=4)):
        pages[(flt.year, flt.camera)] = [(f["taken_at"], f["camera"]) for f in _all_pages(conn, flt) and
                                         queries.browse(conn, flt)["files"]]
        assert queries.browse_count(conn, flt)[0] == len(_all_pages(conn, flt))
    songs = queries.music(conn, queries.BrowseFilter(loc="share:Music", artist="Lanterns"))
    conn.set_trace_callback(None)
    assert sum(len(a["tracks"]) for a in songs["albums"]) == 5
    assert all(t == "2001" for t, _c in [(x[0][:4], x[1]) for x in pages[("2001", "")]])
    camera = pages[("", "Pixel")]
    assert [c for _t, c in camera] == ["Pixel"] * 4
    assert [t for t, _c in camera] == sorted(t for t, _c in camera)
    walks = [s for s in sqls if "FROM media md CROSS JOIN files f" in s or "FROM av CROSS JOIN files f" in s]
    assert len(walks) >= 7
    for sql in walks:
        plan = " ".join(row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + sql))
        assert not re.search(r"\bSCAN (?!\(subquery)", plan), plan
        if "FROM media md" in sql and "COUNT" not in sql:  # read in the order shown, stopping at the page's end
            assert "TEMP B-TREE" not in plan, plan
        assert any(ix in plan for ix in ("media_taken", "media_camera", "av_artist")), plan


def test_filter_lists_are_saved_by_jobs_and_only_read_by_the_page(unraid, conn, monkeypatch):
    """Found live (0.40.2, ~1.9M files on an array disk): Browse worked out its
    filter lists again after every restart, every scan and every five minutes
    of one, reading the whole media and av tables (139 s from a cold simulated
    array disk) while the page's own reads waited for the disk."""
    r = _root(conn, "disk1")
    conn.execute("INSERT INTO media(file_id, camera, extracted_at) VALUES (?, 'Pixel 7', 0)", (_file(conn, r, "", "a"),))

    def counted(*_a, **_k):
        raise AssertionError("Browse read the whole media table on a page load")

    real = queries.facets
    monkeypatch.setattr(queries, "facets", counted)
    with make_client(unraid) as client:
        page = client.get("/browse?loc=share:Photos").text
        assert ">Pixel 7</option>" not in page and "fill in at the end of the next scan" in page
        assert client.get("/browse/facets?loc=share:Photos").status_code == 404   # no page counts them
        monkeypatch.setattr(queries, "facets", real)
        totals.refresh(conn, "scan", None, ["facets"])                           # what a job does at its end
        monkeypatch.setattr(queries, "facets", counted)
        page = client.get("/browse?loc=share:Photos").text
        assert ">Pixel 7</option>" in page and "fill in at the end" not in page
    assert "facets" in totals.COMPUTES


def test_browse_shows_the_page_first_and_fetches_the_rest(unraid):
    c = db.connect(unraid.db_path)
    r = _root(c, "disk1")
    for i in range(130):
        fid = _file(c, r, "2019", f"IMG_{i:04}.jpg")
        c.execute("INSERT INTO media(file_id, camera, extracted_at) VALUES (?, 'Pixel 7', 0)", (fid,))
    c.close()
    with make_client(unraid) as client:
        page = client.get("/browse?loc=share:Photos&dir=2019").text
        assert "IMG_0000.jpg" in page and "IMG_0099.jpg" in page and "IMG_0100.jpg" not in page
        assert "130 files in this folder" in page
        more = re.search(r'hx-get="(/browse/more\?[^"]+)"', page).group(1).replace("&amp;", "&")
        rest = client.get(more).text
        assert "IMG_0100.jpg" in rest and "IMG_0129.jpg" in rest and "IMG_0099.jpg" not in rest
        assert "/browse/more" not in rest                                    # the last page
        # without JavaScript the same link opens the next page on its own
        alone = client.get(more.replace("/browse/more", "/browse")).text
        assert "IMG_0100.jpg" in alone and "Back to the first files" in alone
        search = client.get("/browse?loc=share:Photos&dir=2019&q=IMG").text
        assert 'hx-get="/browse/count?' in search
        assert "130 files match" in client.get("/browse/count?loc=share:Photos&dir=2019&q=IMG").text
        assert client.get("/browse/more?after_dir=" + "x" * 5000).status_code == 422   # SC7: bounded


def _plans(conn, run) -> list[str]:
    sqls = []
    conn.set_trace_callback(sqls.append)
    try:
        run()
    finally:
        conn.set_trace_callback(None)
    return [" | ".join(row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + s))
            for s in sqls if "FROM files f" in s or "FROM media md" in s]


def test_a_name_search_at_the_top_tests_names_in_the_index(conn):
    """A name search from the top of a share read every file's row through
    files_root_state to count the matches (316 s from a cold simulated array
    disk on 2M files). On the (root_id, dir, name) index SQLite tests the name
    first and reads a row only when it matches: a fifth of the reads."""
    r = _root(conn, "disk1")
    for i in range(30):
        _file(conn, r, f"d{i % 3}", f"n{i}")
    flt = queries.BrowseFilter(loc="share:Photos", q="n1")
    assert queries.browse_count(conn, flt) == (11, False)
    for plan in _plans(conn, lambda: (queries.browse(conn, flt), queries.browse_count(conn, flt))):
        assert "sqlite_autoindex_files_1 (root_id=? AND dir>?)" in plan and "files_root_state" not in plan, plan
    # Without a name, files_root_state answers a count from the index alone.
    (plan,) = _plans(conn, lambda: queries.browse_count(conn, queries.BrowseFilter(loc="share:Photos", dups=True)))
    assert "COVERING INDEX files_root_state" in plan, plan


def test_duplicates_only_skips_rows_from_the_index(conn):
    """EXISTS was tested after reading each file's row: a disk with few
    duplicates had every row read for one page (13 times the disk reads)."""
    r = _root(conn, "disk1")
    ids = [_file(conn, r, "d", f"n{i:02}") for i in range(20)]
    conn.execute("INSERT INTO groups(id, method, key, size, file_count, copies, wasted, category, built_at) "
                 "VALUES (1, 'exact', 'k', 1, 2, 2, 1, 'image', 0)")
    for fid in ids[3:5]:
        conn.execute("INSERT INTO group_members(group_id, file_id) VALUES (1, ?)", (fid,))
    flt = queries.BrowseFilter(loc="share:Photos", dups=True)
    assert [f["name"] for f in queries.browse(conn, flt)["files"]] == ["n03", "n04"]
    (plan,) = _plans(conn, lambda: queries.browse(conn, flt))
    assert "group_members_file FOR IN-OPERATOR" in plan, plan


def test_a_year_page_finds_its_files_from_the_indexes_first(conn):
    """A year or camera page sorted every file's full row by date: it read the
    whole share from the disk (467 s cold on a simulated array disk). Now the
    page's ids come from the indexes, then only those rows are read."""
    r = _root(conn, "disk1")
    for i in range(7):
        fid = _file(conn, r, f"d{i % 2}", f"n{i}")
        conn.execute("INSERT INTO media(file_id, taken_at, camera, extracted_at) VALUES (?, ?, 'Pixel 7', 0)",
                     (fid, f"2019-01-0{7 - i} 10:00:00" if i != 3 else "2018-05-05 10:00:00"))
    flt = queries.BrowseFilter(loc="share:Photos", year="2019", per_page=4)
    first = queries.browse(conn, flt)
    assert [f["name"] for f in first["files"]] == ["n6", "n5", "n4", "n2"] and first["next"] == {"skip": 4}
    rest = queries.browse(conn, flt, None, 4)
    assert [f["name"] for f in rest["files"]] == ["n1", "n0"] and rest["next"] is None
    by_camera = queries.browse(conn, queries.BrowseFilter(loc="share:Photos", camera="Pixel 7"))
    assert [f["name"] for f in by_camera["files"]][:2] == ["n3", "n6"]       # oldest first
    # 0.42.0: walking files_root_state still looked up every file's photo
    # details (84 s cold for one year): the year's range of media_taken now.
    ids_plan = _plans(conn, lambda: queries.browse(conn, flt))[0]
    assert "COVERING INDEX media_taken" in ids_plan, ids_plan


def test_thumbnails_are_made_two_at_a_time_without_holding_page_threads(unraid, conn, monkeypatch):
    """A list of 100 photos asked for 100 thumbnails at once: 40 threads read
    the array disk together and the next folder opened waited 12 s behind
    them on a simulated array disk. Thumbnails now wait for one of two slots
    without a thread, so pages are answered meanwhile."""
    import threading
    import time

    from deedoop.web import app as app_mod
    from tests.conftest import scan
    from tests.test_images import jpeg, photo
    from tests.test_scan_feedback import write

    for i in range(6):
        write(unraid.mnt / f"disk1/Photos/p{i}.jpg", jpeg(photo(i + 1)))
    db.set_settings(conn, {"shares": ["Photos"]})
    scan(unraid)
    ids = [r[0] for r in conn.execute("SELECT id FROM files WHERE ext = 'jpg' ORDER BY name")]
    real, lock, now, most = app_mod.make_thumbnail, threading.Lock(), [0], [0]
    release = threading.Event()

    def slow(*a, **k):
        with lock:
            now[0] += 1
            most[0] = max(most[0], now[0])
        release.wait(5)
        try:
            return real(*a, **k)
        finally:
            with lock:
                now[0] -= 1

    monkeypatch.setattr(app_mod, "make_thumbnail", slow)
    with make_client(unraid) as client:
        got: dict[int, int] = {}
        threads = [threading.Thread(target=lambda f=f: got.__setitem__(f, client.get(f"/thumb/{f}").status_code))
                   for f in ids]
        for t in threads:
            t.start()
        deadline = time.monotonic() + 5
        while now[0] < 2 and time.monotonic() < deadline:
            time.sleep(0.01)
        time.sleep(0.2)
        assert now[0] == 2                                                   # two made, four waiting
        assert client.get("/browse?loc=share:Photos").status_code == 200     # pages still answer
        release.set()
        for t in threads:
            t.join(10)
    assert most[0] == 2 and set(got.values()) == {200}


def test_no_gps_and_no_date_skip_rows_from_the_index(conn):
    """A "no GPS" page read each file's row and its photo details, one by
    one, until it found a page: 350 s cold on a simulated array disk."""
    r = _root(conn, "disk1")
    for i in range(20):
        fid = _file(conn, r, "d", f"n{i:02}")
        if i % 4 == 0:
            continue  # not a photo: no details
        conn.execute("INSERT INTO media(file_id, taken_at, gps_lat, gps_lon, extracted_at) VALUES (?, ?, ?, ?, 0)",
                     (fid, None if i % 3 == 0 else "2020-01-01 10:00:00", None if i % 2 else 1.0,
                      None if i % 2 else 2.0))
    no_gps = queries.BrowseFilter(loc="share:Photos", no_gps=True)
    no_date = queries.BrowseFilter(loc="share:Photos", no_date=True)
    assert [f["name"] for f in queries.browse(conn, no_gps)["files"]] == [f"n{i:02}" for i in range(1, 20, 2)]
    assert [f["name"] for f in queries.browse(conn, no_date)["files"]] == ["n03", "n06", "n09", "n15", "n18"]
    assert queries.browse_count(conn, no_gps) == (10, False)
    for flt, ix in ((no_gps, "media_no_gps"), (no_date, "media_taken")):
        plan = _plans(conn, lambda flt=flt: queries.browse(conn, flt))[0]
        assert f"INDEX {ix}" in plan and not re.search(r"SCAN media(?! USING)", plan), plan
