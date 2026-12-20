"""Thumbnails stay cheap and Organize's filters pick the right files (Browse,
which used them first, was removed in 0.43: Unraid's file manager lists folders)."""

from deedoop import db, queries
from tests.test_web import make_client


def _root(c, disk: str, share: str = "Photos") -> int:
    return c.execute("INSERT INTO roots(path, disk, share, user_path, created_at) VALUES (?, ?, ?, ?, 0)",
                     (f"/mnt/{disk}/{share}", disk, share, f"/mnt/user/{share}")).lastrowid


def _file(c, root: int, d: str, name: str, ext: str = "jpg", state: str = "present") -> int:
    return c.execute("INSERT INTO files(root_id, dir, name, size, mtime_ns, dev, inode, nlink, ext, last_seen_run, "
                     "state) VALUES (?, ?, ?, 1, 0, 1, abs(random()), 1, ?, 1, ?)",
                     (root, d, name, ext, state)).lastrowid


def test_organize_filters_pick_the_right_files(conn):
    r = _root(conn, "disk1")
    other = _root(conn, "disk1", "Music")
    for i in range(20):
        fid = _file(conn, r, "d", f"n{i:02}")
        if i % 4 == 0:
            continue  # not a photo: no details
        conn.execute("INSERT INTO media(file_id, taken_at, camera, gps_lat, gps_lon, extracted_at) "
                     "VALUES (?, ?, ?, ?, ?, 0)",
                     (fid, None if i % 3 == 0 else f"{2019 + i % 2}-01-01 10:00:00", "Pixel" if i % 5 else "Nikon",
                      None if i % 2 else 1.0, None if i % 2 else 2.0))
    conn.execute("INSERT INTO media(file_id, taken_at, camera, extracted_at) VALUES (?, '2019-02-02', 'Pixel', 0)",
                 (_file(conn, other, "", "elsewhere"),))

    def names(**kw) -> list[str]:
        return sorted(row["name"] for row in queries.selection(conn, queries.BrowseFilter(loc="share:Photos", **kw)))

    assert names(no_gps=True) == [f"n{i:02}" for i in range(1, 20, 2)]
    assert names(no_date=True) == ["n03", "n06", "n09", "n15", "n18"]
    assert names(year="2019") == ["n02", "n10", "n14"]
    assert names(camera="Nikon") == ["n05", "n10", "n15"]
    assert "elsewhere" not in names()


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


def test_thumb_returns_404_for_gone_or_disabled_root(unraid, conn):
    """/thumb/{id} must return 404 when the file or its container is gone or its root is disabled."""
    from tests.test_archives import make_zip
    from tests.test_images import jpeg, photo
    from tests.test_scan_feedback import write

    p = write(unraid.mnt / "disk1/Photos/a.jpg", jpeg(photo(1)))
    z = write(unraid.mnt / "disk1/Photos/pack.zip", make_zip({"m.jpg": jpeg(photo(2))}))
    r_id = _root(conn, "disk1", "Photos")
    st_p, st_z = p.stat(), z.stat()
    a_id = conn.execute(
        "INSERT INTO files(root_id, dir, name, size, mtime_ns, dev, inode, nlink, ext, last_seen_run, state) "
        "VALUES (?, '', 'a.jpg', ?, ?, 1, 1, 1, 'jpg', 1, 'present')",
        (r_id, st_p.st_size, st_p.st_mtime_ns),
    ).lastrowid
    z_id = conn.execute(
        "INSERT INTO files(root_id, dir, name, size, mtime_ns, dev, inode, nlink, ext, last_seen_run, state) "
        "VALUES (?, '', 'pack.zip', ?, ?, 1, 2, 1, 'zip', 1, 'present')",
        (r_id, st_z.st_size, st_z.st_mtime_ns),
    ).lastrowid
    m_id = conn.execute(
        "INSERT INTO files(root_id, dir, name, container_id, size, mtime_ns, dev, inode, nlink, ext, last_seen_run, state) "
        "VALUES (?, '', 'm.jpg', ?, 10, 0, 0, 0, 1, 'jpg', 1, 'present')",
        (r_id, z_id),
    ).lastrowid

    with make_client(unraid) as client:
        assert client.get(f"/thumb/{a_id}").status_code == 200
        assert client.get(f"/thumb/{m_id}").status_code == 200

        conn.execute("UPDATE files SET state = 'gone' WHERE id = ?", (a_id,))
        assert client.get(f"/thumb/{a_id}").status_code == 404
        conn.execute("UPDATE files SET state = 'present' WHERE id = ?", (a_id,))
        assert client.get(f"/thumb/{a_id}").status_code == 200

        conn.execute("UPDATE files SET state = 'gone' WHERE id = ?", (z_id,))
        assert client.get(f"/thumb/{m_id}").status_code == 404
        conn.execute("UPDATE files SET state = 'present' WHERE id = ?", (z_id,))

        conn.execute("UPDATE roots SET enabled = 0 WHERE id = ?", (r_id,))
        assert client.get(f"/thumb/{a_id}").status_code == 404
        assert client.get(f"/thumb/{m_id}").status_code == 404
