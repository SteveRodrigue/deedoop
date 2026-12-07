"""A mid-sized synthetic index for the page budget tests (test_query_plans.py).

The shape of a real one at a smaller scale: files on 6 disks x 4 shares, a
third of them with a copy elsewhere, photo metadata, song and video details,
Takeout zips with members, review pairs and marks. Groups and page totals are
built by the real code, as at the end of a scan. A few seconds for 40k files.
"""

from __future__ import annotations

from pathlib import Path

from deedoop import db, engine, scanners, totals

SHARES = ("Photos", "Music", "Videos", "Backups")


def build(path: Path, n: int = 40_000, archives: int = 20, members: int = 50) -> dict:
    c = db.connect(path)
    c.execute("PRAGMA synchronous=OFF")
    c.execute("BEGIN")
    rid = 0
    for d in range(1, 7):
        for s in SHARES:
            rid += 1
            c.execute("INSERT INTO roots(id, path, disk, share, user_path, created_at, last_scan_at) "
                      "VALUES (?, ?, ?, ?, ?, 0, 0)", (rid, f"/mnt/disk{d}/{s}", f"disk{d}", s, f"/mnt/user/{s}"))
    dup = n // 3  # files i and i + dup share their content when i % 100 < 35
    c.execute(f"""
        WITH RECURSIVE k(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM k WHERE i < {n})
        INSERT INTO files(id, root_id, dir, name, size, mtime_ns, dev, inode, nlink, ext, state, last_seen_run, error)
        SELECT i, 1 + (i % 24), printf('%d/%02d/album %d', 2000 + (i / 7) % 25, 1 + (i / 3) % 12, (i / 40) % 60),
               printf('file_%07d.%s', i, ext),
               CASE WHEN i % 100 < 35 THEN 1000 + ((i % {dup}) * 7919) % 50000000 ELSE 1000 + (i * 104729) % 80000000 END,
               i, 2049 + (i % 24) / 4, i, 1, ext, CASE WHEN i % 33 = 0 THEN 'gone' ELSE 'present' END, 1,
               CASE WHEN i % 211 = 0 THEN 'Permission denied' END
        FROM (SELECT i, CASE (i % 24 + 23) % 4
                  WHEN 0 THEN CASE i % 5 WHEN 0 THEN 'heic' WHEN 1 THEN 'png' ELSE 'jpg' END
                  WHEN 1 THEN CASE i % 3 WHEN 0 THEN 'flac' ELSE 'mp3' END
                  WHEN 2 THEN CASE i % 4 WHEN 0 THEN 'mkv' ELSE 'mp4' END
                  ELSE CASE i % 6 WHEN 0 THEN 'pdf' WHEN 1 THEN 'docx' WHEN 2 THEN 'txt' ELSE 'dat' END END AS ext
              FROM k)""")
    c.execute(f"""
        WITH RECURSIVE k(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM k WHERE i < {archives})
        INSERT INTO files(id, root_id, dir, name, size, mtime_ns, dev, inode, nlink, ext, last_seen_run)
        SELECT {n} + i, 4 * (1 + i % 6), 'Downloads', printf('takeout-2024%04d-%03d.zip', i / 2, i % 2),
               2000000000 + i, 0, 2049, {n} + i, 1, 'zip', 1 FROM k""")
    c.execute(f"""
        INSERT INTO archives(file_id, kind, takeout_set, part, members, unpacked, indexed_at, media_members,
                             cov_exact, cov_image, cov_new, new_bytes, cov_similar)
        SELECT id, 'zip', CASE WHEN id % 2 = 0 THEN 'disk1:Downloads/takeout-' || (id / 2) END, id % 2, {members},
               500000000, 0, {members}, {members}, 0, 0, 0, 0 FROM files WHERE id > {n}""")
    first_member = n + archives
    c.execute(f"""
        WITH RECURSIVE k(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM k WHERE i < {archives * members})
        INSERT INTO files(id, root_id, dir, name, container_id, size, mtime_ns, dev, inode, nlink, ext, last_seen_run)
        SELECT {first_member} + i, 4 * (1 + ((i - 1) / {members} + 1) % 6), 'Takeout/Google Photos/' || (i % 30),
               printf('IMG_%06d.jpg', i), {n} + 1 + (i - 1) / {members},
               1000 + (((i * 3) % {dup}) * 7919) % 50000000, 0, 0, 0, 1, 'jpg', 1 FROM k""")
    # content key: loose copies share i % dup, archive members (i * 3) % dup, the rest are unique
    c.execute(f"""
        INSERT INTO hashes(file_id, kind, value)
        SELECT id, 'blake3', CAST(printf('%016x%016x', ck, ck * 2654435761) AS BLOB) FROM (
            SELECT id, CASE WHEN container_id != 0 THEN ((id - {first_member}) * 3) % {dup}
                            WHEN id % 100 < 35 THEN id % {dup} ELSE 10000000 + id END AS ck
            FROM files WHERE state = 'present' AND (id % 100 < 60 OR container_id != 0))""")
    c.execute("INSERT INTO hashes(file_id, kind, value) "
              "SELECT file_id, 'partial', substr(value, 1, 16) FROM hashes WHERE kind = 'blake3'")
    c.execute("""
        INSERT INTO hashes(file_id, kind, value)
        SELECT h.file_id, 'img_exact', CAST(printf('i%d', h.file_id / 100) AS BLOB)
        FROM hashes h JOIN files f ON f.id = h.file_id WHERE h.kind = 'blake3' AND f.ext IN ('jpg', 'heic', 'png')""")
    c.execute("""
        INSERT INTO media(file_id, mime, taken_at, camera, width, height, extracted_at)
        SELECT id, 'image/jpeg', printf('%d-%02d-%02d 12:00:00', 2000 + id % 25, 1 + id % 12, 1 + id % 28),
               CASE id % 4 WHEN 0 THEN 'Pixel 7' WHEN 1 THEN 'iPhone 12' WHEN 2 THEN 'Canon EOS' END, 4000, 3000, 0
        FROM files WHERE ext IN ('jpg', 'heic', 'png') AND state = 'present' AND container_id = 0""")
    c.execute("""
        INSERT INTO av(file_id, kind, container, duration, bitrate, acodec, layout, artist, album, title, track, tags,
                       probed_at, vcodec, width, height)
        SELECT id, CASE WHEN ext IN ('mp3', 'flac') THEN 'audio' ELSE 'video' END, ext, 120 + id % 400, 320000, 'aac',
               'a:' || (id % 50), 'Artist ' || (id % 300), 'Album ' || (id % 900), 'Song ' || id, id % 14, 3, 0,
               CASE WHEN ext IN ('mp4', 'mkv') THEN 'h264' END, 1920, 1080
        FROM files WHERE ext IN ('mp3', 'flac', 'mp4', 'mkv') AND state = 'present'""")
    # the key a song or video decision is stored against
    c.execute("INSERT INTO hashes(file_id, kind, value) SELECT file_id, 'mkey', CAST(printf('m%d', file_id) AS BLOB) "
              "FROM av")
    c.execute("""INSERT INTO jobs(id, type, state, created_at, started_at, finished_at, progress)
                 VALUES (1, 'scan', 'done', 0, 0, 1, '{"phase_times": {"walk": 60}}')""")
    c.execute("UPDATE roots SET last_scan_job = 1, last_scan_at = 1")
    c.execute("COMMIT")
    db.set_settings(c, {"similar_matching": True, "similar_media": True, "image_matching": True})
    real = scanners.Scanner.available
    scanners.Scanner.available = lambda self: True  # the photo, song and video groups, without the tools
    try:
        engine.regroup(c, db.get_settings(c))
    finally:
        scanners.Scanner.available = real
    # review queues after the regroup, which drops pairs it has no fingerprints for
    with db.Tx(c):
        c.execute(f"""INSERT OR IGNORE INTO similar_pairs(a, b, pdist, ddist, sort_size, sort_name, sort_folder, sort_date)
            SELECT id, id + 24, id % 9, id % 11, size, name, dir, '2020-01-01' FROM files
            WHERE ext = 'jpg' AND id % 37 = 0 AND container_id = 0 AND state = 'present' AND id + 24 <= {n}""")
        c.execute(f"""INSERT OR IGNORE INTO media_pairs(a, b, kind, score, sort_size, sort_name, sort_folder, sort_date)
            SELECT id, id + 24, 'audio', 0.9, size, name, dir, '2020' FROM files
            WHERE ext = 'mp3' AND id % 41 = 0 AND state = 'present' AND id + 24 <= {n}""")
        c.execute("""INSERT OR IGNORE INTO marks(file_id, keep_id, method, marked_at, size)
            SELECT gm.file_id, (SELECT MIN(file_id) FROM group_members WHERE group_id = g.id), 'exact', 0, g.size
            FROM groups g JOIN group_members gm ON gm.group_id = g.id
            WHERE g.method = 'exact'
              AND gm.file_id != (SELECT MIN(file_id) FROM group_members WHERE group_id = g.id)
            LIMIT 2000""")  # marks are what you chose, not a share of the index
    totals.refresh(c, "scan", 1)
    ids = {
        "group": c.execute("SELECT id FROM groups WHERE method = 'exact' ORDER BY wasted DESC LIMIT 1 OFFSET 20")
                  .fetchone()[0],
        "file": c.execute("SELECT id FROM files WHERE ext = 'jpg' AND state = 'present' AND container_id = 0 "
                          "LIMIT 1 OFFSET 99").fetchone()[0],
        "archive": c.execute("SELECT file_id FROM archives LIMIT 1 OFFSET 3").fetchone()[0],
        "pair": tuple(c.execute("SELECT a, b FROM similar_pairs LIMIT 1 OFFSET 7").fetchone()),
        "media_pair": tuple(c.execute("SELECT a, b FROM media_pairs LIMIT 1 OFFSET 3").fetchone()),
    }
    ids["keep"] = c.execute("SELECT MIN(file_id) FROM group_members WHERE group_id = ?", (ids["group"],)).fetchone()[0]
    c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    c.close()
    return ids
