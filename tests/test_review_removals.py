"""Review removals are found from the decisions, not by reading every pair
(a cold read of every similar pair took ten minutes on a two-million-file
index). The rows must be the same as reading every pair with its decision."""

import random

from deedoop import changes, db, media_similar, similar


def _old_similar(conn, t):
    out = []
    for r in conn.execute(similar.PAIRS_WITH_DECISION + " AND rv.decision IN ('keep_a', 'keep_b', 'remove_both') "
                          "AND fa.state = 'present' AND fb.state = 'present'", {"t": t}):
        if r["decision"] == "remove_both":
            out += [(r["a"], None), (r["b"], None)]
        elif r["keep"] == r["ka"] and r["keep"] != r["kb"]:
            out.append((r["b"], r["a"]))
        elif r["keep"] == r["kb"] and r["keep"] != r["ka"]:
            out.append((r["a"], r["b"]))
    return out


def _old_media(conn):
    out = []
    for r in conn.execute(media_similar.PAIRS_WITH_DECISION + " AND rv.decision IN ('keep_a', 'keep_b', 'remove_both')"):
        if r["decision"] == "remove_both":
            out += [(r["a"], None), (r["b"], None)]
        elif r["keep"] == r["ka"] and r["keep"] != r["kb"]:
            out.append((r["b"], r["a"]))
        elif r["keep"] == r["kb"] and r["keep"] != r["ka"]:
            out.append((r["a"], r["b"]))
    return out


def _fill(conn, seed):
    rnd = random.Random(seed)
    keys = [bytes([k]) * 8 for k in range(12)]
    with db.Tx(conn):
        conn.execute("INSERT INTO roots(id, disk, share, path, user_path, enabled, created_at) VALUES (1, 'disk1', 'P', '/mnt/disk1/P', '/mnt/user/P', 1, 0)")
        for f in range(1, 90):
            state = "gone" if rnd.random() < 0.1 else "present"
            container = 1 if rnd.random() < 0.08 and f > 1 else 0
            conn.execute("INSERT INTO files(id, root_id, dir, name, container_id, size, mtime_ns, dev, inode, nlink,"
                         " ext, state, last_seen_run) VALUES (?, 1, '', ?, ?, 10, 0, 1, ?, 1, 'jpg', ?, 1)",
                         (f, f"f{f}.jpg", container, f, state))
            k = rnd.choice(keys)
            if rnd.random() < 0.6:
                conn.execute("INSERT INTO hashes(file_id, kind, value) VALUES (?, 'img_exact', ?)", (f, k))
            # Content hashes overlap image keys on purpose: a file with an image
            # hash is known by it, never by its content.
            conn.execute("INSERT INTO hashes(file_id, kind, value) VALUES (?, 'blake3', ?)", (f, rnd.choice(keys)))
            conn.execute("INSERT INTO hashes(file_id, kind, value) VALUES (?, 'mkey', ?)", (f, rnd.choice(keys)))
        for _ in range(300):
            a, b = rnd.sample(range(1, 90), 2)
            conn.execute("INSERT OR IGNORE INTO similar_pairs(a, b, pdist, ddist) VALUES (?, ?, ?, 0)", (a, b, rnd.randint(0, 14)))
            conn.execute("INSERT OR IGNORE INTO media_pairs(a, b, kind, score) VALUES (?, ?, 'audio', 0.9)", (a, b))
        for table in ("reviews", "media_reviews"):
            for _ in range(25):
                ka, kb = sorted(rnd.sample(keys, 2)) if rnd.random() < 0.9 else (keys[0], keys[0])
                d = rnd.choice(["keep_a", "keep_b", "remove_both", "both", "not_dup", "later"])
                keep = rnd.choice([ka, kb, keys[5]]) if d in ("keep_a", "keep_b") else None
                conn.execute(f"INSERT OR REPLACE INTO {table}(key_a, key_b, decision, keep, decided_at) VALUES (?, ?, ?, ?, 0)", (ka, kb, d, keep))


def test_review_removals_match_reading_every_pair(unraid, conn):
    for seed in range(6):
        with db.Tx(conn):
            for table in ("reviews", "media_reviews", "similar_pairs", "media_pairs", "hashes", "files", "roots"):
                conn.execute(f"DELETE FROM {table}")
        _fill(conn, seed)
        for t in (4, 8, 14):
            assert sorted(changes.review_removals(conn, t), key=repr) == sorted(_old_similar(conn, t), key=repr)
        assert sorted(media_similar.removals(conn), key=repr) == sorted(_old_media(conn), key=repr)
        assert _old_similar(conn, 14), "the fill must exercise some decisions"
