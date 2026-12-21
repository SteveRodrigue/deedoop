"""The search for the files to hash in full (engine._candidates, hash_full).

2026-12-13: on a 2M-file index on an array disk, phase 9 "Full
hashing likely duplicates" sat in "finding files to read" for 20+ minutes in a
rescan where no file was new: the search read every file of the index (and
held them in memory) to find a few thousand. It now starts from the quick
hashes two files share and reads only the files that can need a full hash."""

import random
import sqlite3

import pytest

from deedoop import db, engine

# The search as it was, kept here as the reference for what the result must be.
_OLD = f"""
    WITH live AS ({engine._LIVE.format(extra=", p.value AS pv",
                                       join="JOIN hashes p ON p.file_id = f.id AND p.kind = 'partial'")}),
    keys AS (SELECT size, pv FROM live GROUP BY size, pv HAVING COUNT(DISTINCT phys) > 1)
    SELECT live.* FROM live JOIN keys USING (size, pv)
    WHERE live.container_id = 0 {{on_disk}}
      AND NOT EXISTS (SELECT 1 FROM hashes h WHERE h.file_id = live.id AND h.kind = 'blake3')
    ORDER BY live.disk, live.dev, live.inode
"""


def _index(path, seed: int) -> sqlite3.Connection:
    """Files on 3 disks with every case the search must get right: copies, a
    hardlink (one copy), same quick hash but another size, gone files, a
    disabled root, archive members, files already hashed in full, tiny files."""
    rnd = random.Random(seed)
    db.init(path)
    c = db.connect(path)
    with db.Tx(c):
        for d in (1, 2, 3):
            c.execute("INSERT INTO roots(id, path, disk, share, user_path, created_at, enabled) "
                      "VALUES (?, ?, ?, 's', '/mnt/user/s', 0, ?)", (d, f"/mnt/disk{d}/s", f"disk{d}", int(d != 3 or seed % 2)))
        for i in range(1, 1500):
            container = rnd.choice([0] * 9 + [1])
            inode = rnd.randrange(1, 1400)  # some files share an inode: hardlinks
            c.execute("INSERT INTO files(id, root_id, dir, name, container_id, size, mtime_ns, dev, inode, nlink, ext, "
                      "state, last_seen_run) VALUES (?, ?, 'd', ?, ?, ?, 0, ?, ?, 1, 'jpg', ?, 1)",
                      (i, rnd.randrange(1, 4), f"f{i}", container, rnd.choice([5, 1000, 2000, 3000]),
                       2049 if container == 0 else 0, inode, rnd.choice(["present"] * 6 + ["gone"])))
            if rnd.random() < 0.8:
                key = rnd.randrange(0, 300)
                c.execute("INSERT INTO hashes(file_id, kind, value) VALUES (?, 'partial', ?)", (i, b"p%d" % key))
                if rnd.random() < 0.5:
                    c.execute("INSERT INTO hashes(file_id, kind, value) VALUES (?, 'blake3', ?)", (i, b"b%d" % key))
    return c


@pytest.mark.parametrize("seed", range(6))
@pytest.mark.parametrize("disk", [None, "disk1", "disk3"])
def test_the_search_finds_exactly_what_the_whole_index_pass_found(tmp_path, seed, disk):
    c = _index(tmp_path / "i.db", seed)
    old = c.execute(_OLD.format(on_disk="AND live.disk = :disk" if disk else ""),
                    {"min": 100, "disk": disk}).fetchall()
    # members listed but not read (no BLAKE3 here) come on top, read from their
    # zip (engine._with_waiting_members, tests/test_archive_unique_sizes.py)
    new = [r for r in engine._candidates(c, "hash_full", 100, disk=disk) if not r["container_id"]]
    assert old or (disk == "disk3" and seed % 2 == 0), "the case needs files to find"  # disk3 off: none
    assert sorted(map(dict, new), key=lambda r: r["id"]) == sorted(map(dict, old), key=lambda r: r["id"])
    order = [(r["disk"], r["dev"], r["inode"]) for r in new]
    assert order == sorted(order)  # each disk read in inode order, hardlinks side by side


def test_the_files_are_read_in_id_order_not_one_seek_per_quick_hash(tmp_path):
    """The old plan: SEARCH p USING COVERING INDEX hashes_kind_value (kind=?),
    then SEARCH f USING INTEGER PRIMARY KEY in the same loop, so every file
    of the index was fetched in quick-hash order (a seek each, on a hard
    disk). Now the quick-hash index is only walked to find the shared ones."""
    c = _index(tmp_path / "i.db", 0)
    plans: list[list[tuple]] = []  # one per query: plan ids repeat from one query to the next
    real = c.execute

    class Spy:
        def execute(self, sql, args=()):
            plans.append([tuple(r) for r in real("EXPLAIN QUERY PLAN " + sql, args).fetchall()])
            return real(sql, args)
    engine._candidates(Spy(), "hash_full", 100)  # type: ignore[arg-type]
    plan = [r for p in plans for r in p]
    walks = [(p, r) for p in plans for r in p if r[3].endswith("hashes_kind_value (kind=?)")]
    assert walks
    # dupv: the shared quick hashes; quick_ids: every quick-hashed file, sorted by
    # id first (big files whose only twin is inside an archive, engine._with_member_twins)
    assert all({x[0]: x[3] for x in p}.get(r[1]) in ("MATERIALIZE dupv", "MATERIALIZE quick_ids")
               for p, r in walks), plan
    assert not [r for r in plan if r[3].startswith("SCAN f")], plan  # nor a pass over the whole files table


def test_per_disk_photo_candidates_filter_roots_before_probing_hashes(tmp_path):
    """Per-disk candidate queries must filter f.root_id via roots before
    running correlated NOT EXISTS lookups in hashes/media, so scanning one disk
    does not probe hashes for photos on every other disk."""
    c = _index(tmp_path / "i.db", 0)
    plans: list[list[str]] = []
    real = c.execute

    class Spy:
        def execute(self, sql, args=()):
            plans.append([r[3] for r in real("EXPLAIN QUERY PLAN " + sql, args).fetchall()])
            return real(sql, args)

    engine._image_candidates(Spy(), 100, disk="disk1")  # type: ignore[arg-type]
    engine._similar_candidates(Spy(), 100, disk="disk1")  # type: ignore[arg-type]
    engine._metadata_candidates(Spy(), disk="disk1")  # type: ignore[arg-type]
    assert len(plans) == 3
    for plan in plans:
        roots_pos = next(i for i, line in enumerate(plan) if "SCAN roots" in line)
        corr_pos = next(i for i, line in enumerate(plan) if "CORRELATED SCALAR SUBQUERY" in line)
        assert roots_pos < corr_pos, plan
    c.close()
