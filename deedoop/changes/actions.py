"""Action creation, queueing, hydration, and completion for deedoop.changes."""

from __future__ import annotations

import json
import sqlite3
import sys
import time
from pathlib import Path

from .. import db, writable
from .marks import (
    ARCHIVE_METHODS,
    KEPT_BACK,
    MARKED_SQL,
    MODES,
    SKIP_ARCHIVE_NEEDS,
    SKIP_KEEP_GOING,
    SKIP_KEPT_ELSEWHERE,
    SKIP_QUEUED,
    UNDO_FAILED,
    ChangeError,
    _archive_needs,
    _join,
    _parent_writable,
    _qpath,
)


def _pkg():
    return sys.modules[__package__]


def _new_action(conn, kind: str, mode: str, label: str, plan_id: int | None = None) -> int:
    return conn.execute("INSERT INTO actions(kind, mode, label, plan_id, created_at) VALUES (?, ?, ?, ?, ?)",
                        (kind, mode, label, plan_id, time.time())).lastrowid


def create_removal(conn: sqlite3.Connection, mnt: Path, mode: str, file_ids: list[int] | None = None) -> int:
    """Turn the marks (or some of them) into a confirmed removal job."""
    _pkg().require_open(conn, mnt)
    if mode not in MODES:
        raise ChangeError("Unknown mode")
    if mode == "delete" and not db.get_settings(conn)["allow_direct_delete"]:
        raise ChangeError("Direct delete is turned off on the Setup screen.")
    rows = conn.execute(
        MARKED_SQL + " WHERE f.state = 'present' AND f.container_id = 0 "  # noqa: S608 - MARKED_SQL constant (SC5)
        "AND (mk.keep_id IS NULL OR (k.state = 'present' AND k.container_id = 0)) "
        "ORDER BY f.size DESC, mk.file_id",
    ).fetchall()
    if file_ids is not None:
        wanted = set(file_ids)
        rows = [r for r in rows if r["file_id"] in wanted]
    removing = {r["file_id"] for r in rows}
    rows = [r for r in rows if r["keep_id"] not in removing]  # never remove a kept copy
    if not rows:
        raise ChangeError("Nothing is marked for removal.")
    # Changes still waiting in the queue count too (issue #64): never remove a copy
    # one of them keeps or an archive one of them removes counts on, nor a copy
    # whose kept copy one of them removes. Those stay marked for later.
    w = _pkg().waiting(conn)
    risky = [r["file_id"] for r in rows if r["keep_id"] is None or r["method"] != "exact"]
    needed = _archive_needs(conn, w.archives, risky)
    # Only copies inside a writable folder; the rest stay marked (SC2).
    wm, cache, left = writable.current(mnt), {}, {}
    ok = []
    for r in rows:
        if r["file_id"] in w.removing:
            why = SKIP_QUEUED
        elif r["file_id"] in w.kept:
            why = SKIP_KEPT_ELSEWHERE
        elif r["keep_id"] is not None and r["keep_id"] in w.removing:
            why = SKIP_KEEP_GOING
        elif r["file_id"] in needed:
            why = SKIP_ARCHIVE_NEEDS
        else:
            why = _pkg().removal_skip(
                wm, mode, _join(r["root_path"], r["dir"], r["name"]),
                _join(r["keep_root"], r["keep_dir"], r["keep_name"]) if r["keep_id"] else "", cache,
            )
        if why:
            left[why] = left.get(why, 0) + 1
        else:
            ok.append(r)
    if not ok:
        raise ChangeError("None of the marked copies can be changed: " +
                          "; ".join(f"{n:,} {why}" for why, n in left.items()) + ".")
    rows = ok
    n = len(rows)
    with db.Tx(conn):
        aid = _pkg()._new_action(conn, "remove", mode, f"Remove {n:,} {'copy' if n == 1 else 'copies'}")
        conn.executemany(
            """INSERT INTO action_items(action_id, seq, file_id, keep_id, method, src_path, src_user, dst_path,
                   keep_path, size, mtime_ns, keep_size, keep_mtime) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            [(aid, i, r["file_id"], r["keep_id"], r["method"], _join(r["root_path"], r["dir"], r["name"]),
              _join(r["user_path"], r["dir"], r["name"]),
              "" if mode == "delete" else _qpath(r["root_path"], aid, r["dir"], r["name"], wm),
              _join(r["keep_root"], r["keep_dir"], r["keep_name"]) if r["keep_id"] else "", r["size"], r["mtime_ns"],
              r["keep_size"],
              r["keep_mtime"]) for i, r in enumerate(rows)])
        conn.executemany("DELETE FROM marks WHERE file_id = ?", [(r["file_id"],) for r in rows])
        _pkg()._enqueue(conn, aid, "action")
    return aid


def create_archive_removal(conn: sqlite3.Connection, mnt: Path, mode: str, level: str, threshold: int | None,
                           file_ids: list[int] | None = None) -> int:
    """Remove whole archives whose every file is already on disk at ``level``.
    Each archive is checked again just before it is removed (run_action)."""
    _pkg().require_open(conn, mnt)
    if mode not in ("quarantine", "delete"):
        raise ChangeError("Archives go to the quarantine or are deleted; they cannot become hardlinks.")
    if mode == "delete" and not db.get_settings(conn)["allow_direct_delete"]:
        raise ChangeError("Direct delete is turned off on the Setup screen.")
    if level not in ARCHIVE_METHODS.values():
        raise ChangeError("Unknown coverage level")
    if level == "similar" and threshold is None:
        raise ChangeError("Similar photo matching is off, so only archives at 100% exact can be removed.")
    # Saved counts only: the job checks every part, and a Takeout as a whole (_set_uncovered).
    rows = _pkg().covered_archives(conn, level, threshold, file_ids, live=False)
    if not rows:
        raise ChangeError("No archive is fully on your disks at that level any more.")
    wm, cache = writable.current(mnt), {}  # only archives inside a writable folder (SC2)
    rows = [r for r in rows if wm.writable(r["path"]) and _parent_writable(r["path"], cache)]
    if not rows:
        raise ChangeError("None of these archives can be changed: they are outside the writable folders.")
    method = next(k for k, v in ARCHIVE_METHODS.items() if v == level)
    n = len(rows)
    with db.Tx(conn):
        aid = _pkg()._new_action(conn, "remove", mode, f"Remove {n:,} {'archive' if n == 1 else 'archives'} "
                                 f"({'100% exact' if level == 'exact' else '100% exact or similar'})")
        conn.executemany(
            """INSERT INTO action_items(action_id, seq, file_id, keep_id, method, src_path, src_user, dst_path,
                   size, mtime_ns) VALUES (?, ?, ?, NULL, ?, ?, ?, ?, ?, ?)""",
            [(aid, i, r["file_id"], method, r["path"], r["user"],
              "" if mode == "delete" else _qpath(r["root_path"], aid, r["dir"], r["name"], wm),
              r["size"], r["mtime_ns"]) for i, r in enumerate(rows)])
        _pkg()._enqueue(conn, aid, "action")
    return aid


def create_move(conn: sqlite3.Connection, mnt: Path, plan_id: int) -> int:
    """Apply a saved plan: every item that would move, still unchanged."""
    from .. import plans

    _pkg().require_open(conn, mnt)
    plans.recheck(conn, plan_id)
    p = plans.get_plan(conn, plan_id)
    if p is None:
        raise ChangeError("No such plan")
    rows = conn.execute(
        """SELECT pi.*, f.dir, f.name, r.path AS root_path FROM plan_items pi
           JOIN files f ON f.id = pi.file_id JOIN roots r ON r.id = f.root_id
           WHERE pi.plan_id = ? AND pi.stale = 0 AND pi.status IN ('move', 'renamed', 'copy')
           ORDER BY pi.src_user""", (plan_id,)).fetchall()
    if not rows:
        raise ChangeError("Nothing in this plan can be moved: no file would move, or all of them changed.")
    # Both ends must be in a writable folder; between two folders (two mounts,
    # even on one disk) a rename is impossible, so the file is copied (SC2).
    wm = writable.current(mnt)
    rows = [dict(r) for r in rows if wm.writable(r["src_path"]) and wm.writable(r["dst_path"])]
    if not rows:
        raise ChangeError("Nothing in this plan can be moved: the files or their destinations are outside the "
                          "writable folders.")
    for r in rows:
        if r["status"] != "copy" and not wm.same_folder(r["src_path"], r["dst_path"]):
            r["status"] = "copy"
    with db.Tx(conn):
        aid = _pkg()._new_action(conn, "move", "move", f"Apply plan “{p['name']}”", plan_id)
        conn.executemany(
            """INSERT INTO action_items(action_id, seq, file_id, src_path, src_user, dst_path, dst_user, quarantine,
                   size, mtime_ns, note) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            [(aid, i, r["file_id"], r["src_path"], r["src_user"], r["dst_path"], r["dst_user"],
              _qpath(r["root_path"], aid, r["dir"], r["name"], wm) if r["status"] == "copy" else "",
              r["size"], r["mtime_ns"], "copy" if r["status"] == "copy" else "") for i, r in enumerate(rows)])
        _pkg()._enqueue(conn, aid, "action")
    return aid


def _enqueue(conn, action_id: int, job_type: str, seqs: list[int] | None = None) -> int:
    params: dict = {"action_id": action_id}
    if seqs is not None:
        params["seqs"] = seqs
    jid = conn.execute("INSERT INTO jobs(type, params, created_at) VALUES (?, ?, ?)",
                       (job_type, json.dumps(params), time.time())).lastrowid
    if job_type == "action":
        conn.execute("UPDATE actions SET job_id = ? WHERE id = ?", (jid, action_id))
    return jid


_ACTION_JOBS = """SELECT id, type, state FROM jobs WHERE state IN ('queued', 'running')
                  AND type IN ('action', 'undo', 'purge') AND json_extract(params, '$.action_id') = ?"""
_JOB_WORDS = {"action": "the change itself", "undo": "an Undo", "purge": "emptying its quarantine"}


# The most files one "Restore selected" can name: one page of a change's list.
MAX_RESTORE = 200


def request_undo(conn: sqlite3.Connection, mnt: Path, action_id: int, seqs: list[int] | None = None) -> int:
    """Queue an Undo. A purge of the same quarantine that is only queued (the
    automatic one, due that day) is called off, so it can never delete the
    files first; anything already running or queued for it is waited for
    (issue #73). With ``seqs``, only those files of the change are put back
    ("Restore selected"); the rest stay in quarantine."""
    _pkg().require_open(conn, mnt)
    a = _pkg().get_action(conn, action_id)
    if a is None or not a["can_undo"]:
        raise ChangeError("This change cannot be undone.")
    if seqs is not None:
        seqs = sorted(set(seqs))
        if not seqs:
            raise ChangeError("Tick the files to restore first.")
        if len(seqs) > MAX_RESTORE:
            raise ChangeError(f"Restore at most {MAX_RESTORE} files at a time, or undo the whole change.")
        marks = ",".join("?" * len(seqs))
        done = [r[0] for r in conn.execute(
            f"SELECT seq FROM action_items WHERE action_id = ? AND status = 'done' AND seq IN ({marks})",  # noqa: S608 - "?" placeholders only (SC5)
            [action_id, *seqs])]
        if not done:
            raise ChangeError("None of the ticked files can be restored: they are already back or deleted.")
        seqs = done
    with db.Tx(conn):
        for j in conn.execute(_ACTION_JOBS, (action_id,)).fetchall():
            if j["type"] == "purge" and j["state"] == "queued":
                conn.execute("UPDATE jobs SET state = 'stopped', error = 'Called off by an Undo', finished_at = ? "
                             "WHERE id = ? AND state = 'queued'", (time.time(), j["id"]))
                continue
            raise ChangeError(f"Wait for {_JOB_WORDS[j['type']]} to finish first: it is already "
                              f"{'running' if j['state'] == 'running' else 'waiting to run'}.")
        return _pkg()._enqueue(conn, action_id, "undo", seqs)


def request_purge(conn: sqlite3.Connection, mnt: Path, action_id: int) -> int:
    _pkg().require_open(conn, mnt)
    with db.Tx(conn):
        j = conn.execute(_ACTION_JOBS, (action_id,)).fetchone()
        if j is not None:
            raise ChangeError(f"Wait for {_JOB_WORDS[j['type']]} to finish first: it is already "
                              f"{'running' if j['state'] == 'running' else 'waiting to run'}.")
        return _pkg()._enqueue(conn, action_id, "purge")


def enqueue_due_purges(conn: sqlite3.Connection, days: int) -> int:
    """Queue a purge for quarantines older than ``days`` (0 keeps them)."""
    if days <= 0:
        return 0
    cutoff = time.time() - days * 86400
    due = conn.execute(
        """SELECT a.id FROM actions a WHERE a.purged_at IS NULL AND a.finished_at < ?
           AND a.state IN ('done', 'stopped', 'failed')
           AND EXISTS (SELECT 1 FROM action_items i WHERE i.action_id = a.id AND i.status = 'done'
                       AND (i.quarantine != '' OR (a.kind = 'remove' AND i.dst_path != '')))
           AND NOT EXISTS (SELECT 1 FROM action_items i WHERE i.action_id = a.id AND i.status = 'done'
                           AND (substr(i.note, 1, ?) = ? OR substr(i.note, 1, ?) = ?))
           AND NOT EXISTS (SELECT 1 FROM jobs j WHERE j.state IN ('queued', 'running')
                           AND j.type IN ('action', 'undo', 'purge')
                           AND json_extract(j.params, '$.action_id') = a.id)""",
        (cutoff, len(UNDO_FAILED), UNDO_FAILED, len(KEPT_BACK), KEPT_BACK)).fetchall()
    with db.Tx(conn):
        for r in due:
            _pkg()._enqueue(conn, r["id"], "purge")
    return len(due)


# -- reading actions ---------------------------------------------------------------


def _hydrate_actions(conn: sqlite3.Connection, rows: list[sqlite3.Row]) -> list[dict]:
    """Attach item summaries and active-job status to action rows in O(1) queries."""
    if not rows:
        return []
    ids = [r["id"] for r in rows]
    agg: dict[int, sqlite3.Row] = {}
    for off in range(0, len(ids), 900):
        chunk = ids[off:off + 900]
        marks = ",".join("?" * len(chunk))
        for row in conn.execute(
            f"""SELECT action_id,
                       COUNT(*) AS total,
                       COALESCE(SUM(CASE WHEN status = 'done' AND quarantine != '' THEN 1 ELSE 0 END), 0) AS q_cnt,
                       COALESCE(SUM(CASE WHEN status = 'done' AND quarantine != '' THEN size ELSE 0 END), 0) AS q_bytes,
                       COALESCE(SUM(CASE WHEN status = 'done' AND (quarantine != '' OR dst_path != '') THEN 1 ELSE 0 END), 0) AS q_rm_cnt,
                       COALESCE(SUM(CASE WHEN status = 'done' AND (quarantine != '' OR dst_path != '') THEN size ELSE 0 END), 0) AS q_rm_bytes,
                       COALESCE(SUM(CASE WHEN status = 'done' AND substr(note, 1, ?) = ? THEN 1 ELSE 0 END), 0) AS undo_failed,
                       COALESCE(SUM(CASE WHEN status = 'done' AND substr(note, 1, ?) = ? THEN 1 ELSE 0 END), 0) AS kept_back,
                       COALESCE(SUM(CASE WHEN status IN ('done', 'purged') THEN size ELSE 0 END), 0) AS done_bytes,
                       COALESCE(MAX(CASE WHEN status IN ('done', 'running') THEN 1 ELSE 0 END), 0) AS has_done
                FROM action_items
                WHERE action_id IN ({marks})
                GROUP BY action_id""",  # noqa: S608 - "?" placeholders only (SC5)
            (len(UNDO_FAILED), UNDO_FAILED, len(KEPT_BACK), KEPT_BACK, *chunk),
        ):
            agg[row["action_id"]] = row
    # A change whose job a restart interrupted waits for Resume or Dismiss on
    # the Dashboard: say so rather than a bare "queued" (2026-12-21).
    held_ids = {
        r[0]
        for r in conn.execute(
            "SELECT json_extract(params, '$.action_id') FROM jobs WHERE state = 'interrupted' AND type = 'action'"
        )
        if r[0] is not None
    }
    busy_ids = {
        r[0]
        for r in conn.execute(
            "SELECT json_extract(params, '$.action_id') FROM jobs "
            "WHERE state IN ('queued', 'running') AND type IN ('action', 'undo', 'purge')"
        )
        if r[0] is not None
    }
    out: list[dict] = []
    for r in rows:
        a = dict(r)
        a["counts"] = json.loads(a["counts"] or "{}")
        m = agg.get(a["id"])
        if m is None:
            a["quarantined"] = 0
            a["quarantined_bytes"] = 0
            a["total"] = 0
            a["undo_failed"] = 0
            a["kept_back"] = 0
            a["done_bytes"] = 0
            has_done = False
        else:
            if a["kind"] == "remove":
                a["quarantined"], a["quarantined_bytes"] = m["q_rm_cnt"], m["q_rm_bytes"]
            else:
                a["quarantined"], a["quarantined_bytes"] = m["q_cnt"], m["q_bytes"]
            a["total"] = m["total"]
            a["undo_failed"] = m["undo_failed"]
            a["kept_back"] = m["kept_back"]
            a["done_bytes"] = m["done_bytes"]
            has_done = bool(m["has_done"])
        a["can_undo"] = has_done and a["mode"] != "delete" and a["state"] in ("done", "stopped", "failed")
        a["busy"] = a["id"] in busy_ids
        a["interrupted"] = a["id"] in held_ids
        out.append(a)
    return out


def list_actions(conn: sqlite3.Connection, limit: int = 100) -> list[dict]:
    rows = conn.execute("SELECT * FROM actions ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    return _hydrate_actions(conn, rows)


def get_action(conn: sqlite3.Connection, action_id: int) -> dict | None:
    r = conn.execute("SELECT * FROM actions WHERE id = ?", (action_id,)).fetchone()
    return _hydrate_actions(conn, [r])[0] if r else None


def action_items(conn: sqlite3.Connection, action_id: int, status: str = "", page: int = 1,
                 per_page: int = 200) -> tuple[list[dict], int, dict]:
    counts = {r[0]: r[1] for r in conn.execute(
        "SELECT status, COUNT(*) FROM action_items WHERE action_id = ? GROUP BY status", (action_id,))}
    where, args = "action_id = ?", [action_id]
    if status:
        where += " AND status = ?"
        args.append(status)
    total = conn.execute(f"SELECT COUNT(*) FROM action_items WHERE {where}", args).fetchone()[0]  # noqa: S608 - fixed column clauses + "?" placeholders (SC5)
    rows = conn.execute(f"SELECT * FROM action_items WHERE {where} ORDER BY seq LIMIT ? OFFSET ?",  # noqa: S608 - fixed column clauses + "?" placeholders (SC5)
                        args + [per_page, (max(page, 1) - 1) * per_page]).fetchall()
    return [dict(r) for r in rows], total, counts


def _finish(conn, action_id: int, state: str | None = None) -> dict:
    counts = {r[0]: r[1] for r in conn.execute(
        "SELECT status, COUNT(*) FROM action_items WHERE action_id = ? GROUP BY status", (action_id,))}
    sets, args = ["counts = ?"], [json.dumps(counts)]
    if state:
        sets.append("state = ?")
        args.append(state)
    conn.execute(f"UPDATE actions SET {', '.join(sets)} WHERE id = ?", args + [action_id])  # noqa: S608 - fixed column names + "?" placeholders (SC5)
    return counts


def settle_orphans(conn: sqlite3.Connection) -> list[int]:
    """Close every change still marked queued or running whose job is over.

    Found live (2026-12-21): a change showed "queued" for good with nothing
    running and no way to start, undo or dismiss it. Its job had ended (a
    restart interrupted it before it started a file and the notice was
    dismissed, or recording its end failed) while the change itself never
    heard. Called when deedoop starts and after each job: one read of the
    small actions table joined to its job by id, writes only for a stray.
    Returns the ids it closed."""
    rows = conn.execute(
        "SELECT a.id, j.state FROM actions a JOIN jobs j ON j.id = a.job_id "
        "WHERE a.state IN ('queued', 'running') AND j.state NOT IN ('queued', 'running', 'interrupted')"
    ).fetchall()
    for r in rows:
        close_action(conn, r["id"], "action", state="stopped" if r["state"] == "stopped" else "failed")
    return [r["id"] for r in rows]


def close_action(conn: sqlite3.Connection, action_id: int | None, job_type: str = "action",
                 state: str = "failed") -> None:
    """A change job ended without recording its end (its process was killed,
    out of memory say, or its last step failed): mark an interrupted change
    failed so it gets its Undo button and its quarantine is emptied on time,
    or refresh counts/completion state for an interrupted Undo or purge. Items
    it left half-way stay 'running' until Undo, Resume or emptying looks at
    them (issue #68)."""
    if action_id is None:
        return
    with db.Tx(conn):
        if job_type == "action":
            cur = conn.execute("UPDATE actions SET state = ?, finished_at = COALESCE(finished_at, ?) "
                               "WHERE id = ? AND state IN ('queued', 'running')", (state, time.time(), action_id))
            if cur.rowcount:
                _pkg()._finish(conn, action_id)
            return
        row = conn.execute("SELECT kind, state, plan_id FROM actions WHERE id = ?", (action_id,)).fetchone()
        if row is None:
            return
        if job_type == "undo":
            left = conn.execute(
                "SELECT COUNT(*) FROM action_items WHERE action_id = ? AND status IN ('done', 'running')",
                (action_id,),
            ).fetchone()[0]
            has_undone = conn.execute(
                "SELECT 1 FROM action_items WHERE action_id = ? AND status = 'undone' LIMIT 1",
                (action_id,),
            ).fetchone() is not None
            if left == 0 and has_undone:
                conn.execute("UPDATE actions SET undone_at = COALESCE(undone_at, ?) WHERE id = ?",
                             (time.time(), action_id))
                _pkg()._finish(conn, action_id, "undone")
            else:
                _pkg()._finish(conn, action_id)
            if row["plan_id"]:
                from .. import plans

                plans.recheck(conn, row["plan_id"])
        elif job_type == "purge":
            left = conn.execute(
                "SELECT 1 FROM action_items WHERE action_id = ? AND status IN ('done', 'running') "
                "AND (quarantine != '' OR (? = 'remove' AND dst_path != '')) LIMIT 1",
                (action_id, row["kind"]),
            ).fetchone()
            if left is None:
                conn.execute("UPDATE actions SET purged_at = COALESCE(purged_at, ?) WHERE id = ?",
                             (time.time(), action_id))
            _pkg()._finish(conn, action_id)
