"""Disk execution, crash reconciliation, Undo, and Purge for deedoop.changes."""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import stat
import sys
import time
import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import blake3

from .. import config, db, pace, writable
from ..control import Control, Status, Stopped, fmt_bytes
from ..hashing import Expected, FileChanged
from ..scanner import QUARANTINE_DIR
from .marks import (
    ARCHIVE_METHODS,
    CHECKED_METHODS,
    KEPT_BACK,
    PROGRESS_SECONDS,
    SKIP_HARDLINK,
    SKIP_KEEP_GOING,
    SKIP_KEPT_ELSEWHERE,
    SKIP_OUTSIDE,
    UNDO_FAILED,
    ChangeError,
    Skip,
    Waiting,
    _join,
)

log = logging.getLogger(__package__)


def _pkg():
    return sys.modules[__package__]


@dataclass
class RunContext:
    db_path: Path
    mnt: Path
    action_id: int
    control: Control
    status: Status
    job_id: int | None = None
    # An Undo of only these files of the change ("Restore selected"); None: all.
    seqs: tuple[int, ...] | None = None
    # Set when the job moved the saved page totals by what it changed
    # (totals.ChangeTotals); the worker then does not count them all again.
    totals_patched: bool = False


def _matches(path: str, size: int, mtime_ns: int) -> os.stat_result:
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        raise Skip("the file is no longer there") from None
    if not stat.S_ISREG(st.st_mode):
        raise Skip("not a regular file any more")
    if st.st_size != size or st.st_mtime_ns != mtime_ns:
        raise Skip("the file changed since the last scan")
    return st


def _inside(path: str, mnt: Path) -> None:
    sp = _pkg().safepath
    try:
        sp.check(path)
    except sp.UnsafePath:
        raise Skip("unsafe path") from None
    if not sp.inside(os.path.dirname(path), str(mnt)):
        raise Skip(f"outside {mnt}")


# Every rename, link and delete below goes through deedoop.safepath (rule SC2),
# which refuses to follow a symbolic link anywhere in the path.


def _fs(fn, *args, **kw):
    sp = _pkg().safepath
    try:
        return fn(*args, **kw)
    except sp.Exists:
        raise Skip("something is already at the destination") from None
    except sp.UnsafePath as e:
        raise Skip(str(e)) from None


def _makedirs(path: str) -> list[str]:
    """Create the missing folders above ``path``; return them, top first."""
    made: list[str] = []
    d = os.path.dirname(path)
    missing = []
    while d and not os.path.isdir(d):
        missing.append(d)
        d = os.path.dirname(d)
    pkg = _pkg()
    for m in reversed(missing):
        pkg._fs(pkg.safepath.mkdir, m, config.folder_mode())
        made.append(m)
    return made


def _rmdirs(dirs: list[str]) -> None:
    sp = _pkg().safepath
    for d in reversed(dirs):
        try:
            sp.rmdir(d)
        except OSError:
            pass  # not empty, or already gone


def _rename_noclobber(src: str, dst: str) -> None:
    pkg = _pkg()
    pkg._fs(pkg.safepath.rename_noclobber, src, dst)


def _unlink(path: str, missing_ok: bool = False) -> None:
    pkg = _pkg()
    pkg._fs(pkg.safepath.unlink, path, missing_ok=missing_ok)


def _hash_file(path: str, size: int, mtime_ns: int, checkpoint=None, on_bytes=None) -> bytes:
    try:
        return _pkg().full_hash(path, Expected(size, mtime_ns), checkpoint=checkpoint, on_bytes=on_bytes)
    except FileChanged:
        raise Skip("the file changed while it was being checked") from None


def _checking(status: Status | None, total: int) -> Callable[[int], None] | None:
    """Bytes read while two copies are compared, shown as the job's step
    (a pair of 3 GB videos takes minutes: never silent, see heartbeat.py)."""
    if status is None:
        return None
    seen, last = [0], [0.0]

    def on_bytes(n: int) -> None:
        seen[0] += n
        now = time.monotonic()
        if now - last[0] >= PROGRESS_SECONDS or seen[0] >= total:
            last[0] = now
            status.set(step=f"reading both copies again: {fmt_bytes(seen[0])} of {fmt_bytes(total)}")

    return on_bytes


def _verify_same(item, ctl: Control, src: str | None = None, keep: str | None = None,
                 keep_size: int | None = None, keep_mtime: int | None = None, status: Status | None = None) -> None:
    """Read both copies again: they must still hold the same content.
    ``src`` and ``keep`` default to the item's paths (the quarantine and the
    kept copy's current place when the quarantine is emptied)."""
    method = item["method"]
    src = src or item["src_path"]
    keep = keep or item["keep_path"]
    keep_size = item["keep_size"] if keep_size is None else keep_size
    keep_mtime = item["keep_mtime"] if keep_mtime is None else keep_mtime
    pkg = _pkg()
    try:
        if method == "exact":
            on_bytes = _checking(status, item["size"] + keep_size)
            a = pkg._hash_file(src, item["size"], item["mtime_ns"], ctl.checkpoint, on_bytes)
            b = pkg._hash_file(keep, keep_size, keep_mtime, ctl.checkpoint, on_bytes)
            if a != b:
                raise Skip("the two copies are no longer identical")
        elif method == "image":
            _verify_image(src, keep, item, keep_size, keep_mtime, ctl)
        elif method == "media":
            _verify_media(src, keep, item, keep_size, keep_mtime, ctl)
    finally:
        if status is not None and method == "exact":
            status.set(step="")
    # similar, media_similar: you looked at or listened to both copies in Review;
    # the checks before it (unchanged, kept copy present) still apply.


def _verify_image(src: str, keep: str, item, keep_size: int, keep_mtime: int, ctl: Control) -> None:
    from ..imaging import NotAnImage, read_and_hash_image
    from ..scanner import ext_of

    try:
        ha = read_and_hash_image(src, ext_of(src), Expected(item["size"], item["mtime_ns"]), ctl.checkpoint)
        hb = read_and_hash_image(keep, ext_of(keep), Expected(keep_size, keep_mtime), ctl.checkpoint)
    except (FileChanged, NotAnImage):
        raise Skip("could not check the two photos again") from None
    if not ha.get("img_exact") or ha.get("img_exact") != hb.get("img_exact"):
        raise Skip("the two photos no longer have the same image data")


def _verify_media(src: str, keep: str, item, keep_size: int, keep_mtime: int, ctl: Control) -> None:
    # Milestone 7: both files are read again and must still hold the same
    # audio and video streams.
    from ..media_index import hash_one

    ka, va = hash_one(src, item["size"], item["mtime_ns"])
    ctl.checkpoint()
    kb, vb = hash_one(keep, keep_size, keep_mtime)
    if ka != "stream" or kb != "stream":
        raise Skip("could not check the two recordings again")
    if va != vb:
        raise Skip("the two files no longer hold the same recording")


def _writable(path: str, mnt: Path) -> None:
    if not writable.current(mnt).writable(path):
        raise Skip(SKIP_OUTSIDE)


def _in_takeout_set(conn, file_id: int) -> bool:
    r = conn.execute("SELECT takeout_set FROM archives WHERE file_id = ?", (file_id,)).fetchone()
    return bool(r and r["takeout_set"])


# (action id, takeout set) -> why a part of that set cannot go, or None: checked
# once per set and run, the first time one of its parts comes up. Cleared when a
# run starts (jobs run one at a time), so it never outlives the run.
_SET_CHECKS: dict[tuple[int, str], str | None] = {}


def _set_uncovered(conn, item: sqlite3.Row, level: str, threshold: int | None, ctl: Control,
                   exclude) -> str | None:
    """A Takeout goes with all its parts or not at all. Before any part goes,
    every other waiting part of its set is checked (and if a sibling already
    ended up skipped or failed, this part stays too). Each part is still
    checked again just before it is removed."""
    from ..archive_index import uncovered_member

    r = conn.execute("SELECT takeout_set FROM archives WHERE file_id = ?", (item["file_id"],)).fetchone()
    if r is None or not r["takeout_set"]:
        return None
    bad = conn.execute(
        """SELECT ai.src_user, ai.status, ai.note FROM action_items ai CROSS JOIN archives a ON a.file_id = ai.file_id
           WHERE ai.action_id = ? AND a.takeout_set = ? AND ai.file_id != ? AND ai.status IN ('skipped', 'failed')
           ORDER BY ai.seq LIMIT 1""",
        (item["action_id"], r["takeout_set"], item["file_id"]),
    ).fetchone()
    if bad is not None:
        return f"another part of this Takeout, {bad['src_user']}, stays: {bad['note'] or bad['status']}"
    key = (item["action_id"], r["takeout_set"])
    if key not in _SET_CHECKS:
        reason = None
        for o in conn.execute(
                """SELECT ai.file_id, ai.src_user FROM action_items ai CROSS JOIN archives a ON a.file_id = ai.file_id
                   WHERE ai.action_id = ? AND a.takeout_set = ? AND ai.file_id != ? AND ai.status = 'pending'
                   ORDER BY ai.seq""", (item["action_id"], r["takeout_set"], item["file_id"])):
            if why := uncovered_member(conn, o["file_id"], level, threshold, ctl.checkpoint, json_only_ok=True,
                                       exclude=exclude):
                reason = f"another part of this Takeout, {o['src_user']}, stays: {why}"
                break
        _SET_CHECKS[key] = reason
    return _SET_CHECKS[key]


def _count_repeated_names(conn, file_id: int, path: str) -> None:
    """A zip indexed before repeated paths were counted (issue #65): count them
    now from its central directory, so the check below sees them."""
    r = conn.execute("SELECT kind, unstored FROM archives WHERE file_id = ?", (file_id,)).fetchone()
    if r is None or r["kind"] != "zip" or r["unstored"] is not None:
        return
    from ..archives import zip_repeated_names

    try:
        n = zip_repeated_names(path)
    except (OSError, ValueError, zipfile.BadZipFile) as e:
        raise Skip(f"could not list the files inside again: {e}") from None
    conn.execute("UPDATE archives SET unstored = ? WHERE file_id = ?", (n, file_id))


def _remove_archive(conn, item: sqlite3.Row, mode: str, mnt: Path, ctl: Control, w: Waiting | None = None) -> dict:
    """A whole archive: unchanged since the scan, and every file inside still
    has an unchanged copy on disk at the level you confirmed."""
    from ..archive_index import uncovered_member

    src = item["src_path"]
    _inside(src, mnt)
    _writable(src, mnt)
    _matches(src, item["size"], item["mtime_ns"])
    _count_repeated_names(conn, item["file_id"], src)
    level = ARCHIVE_METHODS[item["method"]]
    threshold = _threshold(db.get_settings(conn))
    if level == "similar" and threshold is None:
        raise Skip("similar photo matching was turned off")
    # A loose copy another waiting change will remove does not count (issue #64).
    if reason := uncovered_member(conn, item["file_id"], level, threshold, ctl.checkpoint,
                                  json_only_ok=_in_takeout_set(conn, item["file_id"]),
                                  exclude=w.removing if w else frozenset()):
        raise Skip(reason)
    if reason := _set_uncovered(conn, item, level, threshold, ctl, w.removing if w else frozenset()):
        raise Skip(reason)
    ctl.checkpoint()
    if mode == "delete":
        _unlink(src)
        return {"note": "deleted"}
    if mode != "quarantine":
        raise Skip("archives go to the quarantine or are deleted")
    q = item["dst_path"]
    _inside(q, mnt)
    if not writable.current(mnt).same_folder(src, q):
        raise Skip("the quarantine is not in the same writable folder")
    made = _makedirs(q)
    _pkg()._rename_noclobber(src, q)
    return {"note": "", "made_dirs": made}


def _remove(item: sqlite3.Row, mode: str, mnt: Path, ctl: Control, w: Waiting | None = None,
            status: Status | None = None, paranoid: bool = False) -> dict:
    src, keep = item["src_path"], item["keep_path"]
    if w is not None:  # issue #64: checked again, a change may have been queued since this one
        if item["file_id"] in w.kept:
            raise Skip(SKIP_KEPT_ELSEWHERE)
        if item["keep_id"] is not None and item["keep_id"] in w.removing:
            raise Skip(SKIP_KEEP_GOING)
    _inside(src, mnt)
    _writable(src, mnt)
    st = _matches(src, item["size"], item["mtime_ns"])
    pkg = _pkg()
    if item["keep_id"] is None:
        # "Mark all for removal" / "Remove both": you chose to keep no copy, so
        # there is nothing to compare with and nothing to link to.
        if mode == "hardlink":
            raise Skip("no copy is kept, so there is nothing to link to")
        ctl.checkpoint()
        if mode == "delete":
            _unlink(src)
            return {"note": "deleted; no copy kept"}
        q = item["dst_path"]
        _inside(q, mnt)
        if not writable.current(mnt).same_folder(src, q):
            raise Skip("the quarantine is not in the same writable folder")
        made = _makedirs(q)
        pkg._rename_noclobber(src, q)
        return {"note": "no copy kept", "made_dirs": made}
    try:
        ks = _matches(keep, item["keep_size"], item["keep_mtime"])
    except Skip as e:
        raise Skip(f"the copy to keep: {e}") from None
    if (st.st_dev, st.st_ino) == (ks.st_dev, ks.st_ino):
        raise Skip("it is the same file as the copy to keep (a hardlink)")
    if mode == "hardlink":
        if item["method"] != "exact":
            raise Skip("only exact copies can become hardlinks")
        if st.st_dev != ks.st_dev:
            raise Skip("on another disk: a hardlink needs both copies on the same disk")
        if not writable.current(mnt).same_folder(src, keep):
            raise Skip(SKIP_HARDLINK)
    if mode != "quarantine" and paranoid:
        # Paranoid mode: a delete cannot be undone and a hardlink swaps the
        # content, so read both copies now. A quarantine move is a rename that
        # Undo reverses; its read waits until the quarantine is emptied (run_purge).
        _verify_same(item, ctl, status=status)
    ctl.checkpoint()
    if mode == "delete":
        _unlink(src)
        return {"note": "deleted"}
    q = item["dst_path"]
    _inside(q, mnt)
    if not writable.current(mnt).same_folder(src, q):
        raise Skip("the quarantine is not in the same writable folder")
    made = _makedirs(q)
    pkg._rename_noclobber(src, q)
    if mode == "hardlink":
        try:
            pkg._fs(pkg.safepath.link, keep, src)
        except (OSError, Skip) as e:
            try:
                pkg._rename_noclobber(q, src)  # put it back
            except (OSError, Skip) as rb_e:
                log.error("hardlink failed for %s (%s) and could not restore from quarantine %s (%s)",
                          src, e, q, rb_e)
                raise OSError(
                    f"could not make the hardlink ({getattr(e, 'strerror', None) or e}); "
                    f"could not put the original back either (still in quarantine at {q}: "
                    f"{getattr(rb_e, 'strerror', None) or rb_e})"
                ) from None
            _rmdirs(made)
            raise Skip(f"could not make the hardlink: {getattr(e, 'strerror', None) or e}") from None
        return {"note": "now a hardlink to the kept copy; original in quarantine", "made_dirs": made}
    return {"note": "", "made_dirs": made}


def _copy_verified(src: str, dst: str, size: int, mtime_ns: int, ctl: Control) -> None:
    tmp = dst + ".deedoop-partial"
    if os.path.lexists(tmp):
        raise Skip("a leftover partial copy is in the way")
    pkg = _pkg()
    want = pkg._hash_file(src, size, mtime_ns, ctl.checkpoint)
    try:
        with pkg._fs(pkg.safepath.open_read, src) as fi, pkg._fs(pkg.safepath.open_new, tmp) as fo:
            h = blake3.blake3()
            while True:
                ctl.checkpoint()
                b = fi.read(4 << 20)
                if not b:
                    break
                pace.spend(len(b))
                fo.write(b)
            fo.flush()
            os.fsync(fo.fileno())
        pkg.shutil.copystat(src, tmp, follow_symlinks=False)
        with pkg._fs(pkg.safepath.open_read, tmp) as f:
            while b := f.read(4 << 20):
                ctl.checkpoint()
                pace.spend(len(b))
                h.update(b)
        if h.digest() != want:
            raise Skip("the copy did not match the original")
        pkg._rename_noclobber(tmp, dst)
    finally:
        if os.path.lexists(tmp):
            _unlink(tmp, missing_ok=True)


def _move(item: sqlite3.Row, mnt: Path, ctl: Control) -> dict:
    src, dst = item["src_path"], item["dst_path"]
    _inside(src, mnt)
    _inside(dst, mnt)
    _writable(src, mnt)
    _writable(dst, mnt)
    _matches(src, item["size"], item["mtime_ns"])
    if os.path.lexists(dst) or (item["dst_user"] and os.path.lexists(item["dst_user"])):
        raise Skip("something is already at the destination")
    if item["quarantine"]:
        _inside(item["quarantine"], mnt)
        if not writable.current(mnt).same_folder(src, item["quarantine"]):
            raise Skip("the quarantine is not in the same writable folder")
    pkg = _pkg()
    made = _makedirs(dst)
    try:
        if item["quarantine"]:
            pkg._copy_verified(src, dst, item["size"], item["mtime_ns"], ctl)
            copy = os.lstat(dst)
            q = item["quarantine"]
            made_q: list[str] = []
            try:
                made_q = _makedirs(q)
                pkg._rename_noclobber(src, q)
            except BaseException:
                # The original stays where it was, so the checked copy goes:
                # left there, it would be a duplicate the index knows nothing
                # about (issue #74).
                _rmdirs(made_q)
                try:
                    now = os.lstat(dst)
                except OSError:
                    now = None
                if now is not None and (now.st_dev, now.st_ino) == (copy.st_dev, copy.st_ino):
                    _unlink(dst)
                raise
            return {"note": "copied and checked; original in quarantine", "made_dirs": made + made_q}
        try:
            pkg._rename_noclobber(src, dst)
        except OSError as e:
            raise Skip(f"could not move: {e.strerror}") from None
    except BaseException:
        _rmdirs(made)
        raise
    return {"note": "", "made_dirs": made}


def _locate(conn, path: str) -> tuple[int, str, str] | None:
    """The index root, folder and name of a physical path."""
    best = None
    for r in conn.execute("SELECT id, path FROM roots WHERE enabled = 1"):
        p = r["path"].rstrip("/") + "/"
        if path.startswith(p) and (best is None or len(p) > len(best[1])):
            best = (r["id"], p)
    if best is None:
        return None
    rel = path[len(best[1]):]
    d, _, n = rel.rpartition("/")
    return best[0], d, n


def _index_moved(conn, file_id: int, path: str) -> None:
    loc = _locate(conn, path)
    if loc is None:
        conn.execute("UPDATE files SET state = 'gone' WHERE id = ?", (file_id,))
        return
    conn.execute("DELETE FROM files WHERE root_id = ? AND dir = ? AND name = ? AND container_id = 0 AND id != ?",
                 (*loc, file_id))
    conn.execute("UPDATE files SET root_id = ?, dir = ?, name = ?, state = 'present' WHERE id = ?", (*loc, file_id))


def _index_stat(conn, file_id: int, path: str) -> None:
    """Record a file's new inode, date and size after a change that kept its
    bytes (a hardlink to an exact copy, a checked copy, an Undo). Listed in
    same_content, it keeps its photo details, fingerprint and archive contents
    rather than having the triggers drop them for the next scan (issue #71).
    Called inside the item's transaction."""
    try:
        st = os.lstat(path)
    except OSError:
        return
    conn.execute("INSERT OR IGNORE INTO same_content(file_id) VALUES (?)", (file_id,))
    conn.execute("UPDATE files SET dev = ?, inode = ?, nlink = ?, mtime_ns = ?, size = ? WHERE id = ?",
                 (st.st_dev, st.st_ino, st.st_nlink, st.st_mtime_ns, st.st_size, file_id))
    conn.execute("DELETE FROM same_content WHERE file_id = ?", (file_id,))


def _set_members_state(conn, archive_id: int, state: str) -> None:
    """An archive's members (and those of archives inside it) follow it."""
    # "container_id != 0" lets SQLite use the members-only index (else a full table read).
    conn.execute("UPDATE files SET state = ? WHERE container_id != 0 AND container_id IN "
                 "(SELECT ? UNION ALL SELECT id FROM files WHERE container_id = ? AND container_id != 0)",
                 (state, archive_id, archive_id))


def _threshold(settings: dict) -> int | None:
    """The similar photo threshold while similar matching is on, else None."""
    from .. import scanners
    from ..similar import DEFAULT_THRESHOLD, MAX_DISTANCE

    if not (settings["similar_matching"] and scanners.active(settings, "photo")):
        return None
    try:
        return max(0, min(int(settings["similar_threshold"]), MAX_DISTANCE))
    except (TypeError, ValueError):
        return DEFAULT_THRESHOLD


def _refresh_groups(conn, file_ids: set[int], say: Callable[..., None] | None = None,
                    track=None, cover=None) -> None:
    """Bring the groups and the archive coverage up to date with the files a
    change touched (removed, moved, linked or put back).

    Only what those files take part in is worked out again: the exact and
    same-photo groups of their hashes, the archives holding the same content,
    and the similar and re-encoded groups when one of the files is in them.
    A full regroup and coverage pass (minutes on a big index, part of it
    holding the write lock) used to run after every change, even of one file,
    and after every Undo (issue #76).

    ``say(step=, done=, todo=, unit=)`` hears each step, for the job's status
    and log: this part once ran for hours with nothing to show for it.
    ``track`` (totals.ChangeTotals) reads the groups about to be rebuilt;
    ``cover`` (archive_index.CoverageChange) moves the archives' coverage by
    what changed instead of working out every member again."""
    from .. import scanners
    from ..archive_index import archives_sharing, refresh_coverage
    from ..engine import rebuild_exact_groups, rebuild_image_groups

    if not file_ids:
        return
    say = say or (lambda **kw: None)
    s = db.get_settings(conn)
    ids = set(file_ids)
    say(step=f"looking up {len(ids):,} changed files")
    # an archive's members (and those of archives inside it) went with it
    ids |= _ids(conn, "SELECT id FROM files WHERE container_id != 0 AND container_id IN ({0})", ids)
    ids |= _ids(conn, "SELECT id FROM files WHERE container_id != 0 AND container_id IN ({0})", ids)
    blake = set(_values(conn, ids, "blake3"))
    members = scanners.active(s, "archive")
    min_size = max(1, int(s["min_size"]))
    photo = scanners.active(s, "photo")
    imgs = set(_values(conn, ids, "img_exact")) if photo and s["image_matching"] else set()
    # songs and videos: the groups of their stream hashes, and the re-encoded
    # groups of the pairs they are in (a put-back file rejoins its groups too)
    kinds = bool(scanners.media_kinds(s))
    media = set(_values(conn, ids, "stream")) if kinds else set()  # the media groups' keys
    in_media = set(_ids(conn, "SELECT a FROM media_pairs WHERE a IN ({0}) UNION "
                              "SELECT b FROM media_pairs WHERE b IN ({0})", ids)) if kinds else set()
    if track is not None:
        say(step="reading the groups before")
        track.groups_before(conn, blake, imgs, media)
    if blake:
        say(step="exact copies")
        rebuild_exact_groups(conn, min_size, members=members, only=blake)
    if imgs:
        say(step="same photo, other metadata")
        rebuild_image_groups(conn, min_size, members=members, only=imgs)
    if photo and s["similar_matching"] and (paired := _ids(
            conn, "SELECT a FROM similar_pairs WHERE a IN ({0}) UNION SELECT b FROM similar_pairs WHERE b IN ({0})", ids)):
        from ..similar import rebuild_similar_for_files

        say(step="similar photos")
        rebuild_similar_for_files(conn, _threshold(s) or 0, set(paired))  # only the groups around them
    if media or in_media:
        from .. import media_similar
        from ..media_index import rebuild_media_groups

        say(step="songs and videos")
        if media:
            rebuild_media_groups(conn, scanners.media_exts(s), min_size, only=media)
        if in_media:
            media_similar.rebuild_for_files(conn, in_media)
    # A removed copy can be the one an archive counted on: its coverage is
    # worked out again, so the Archives tab never shows a stale 100%.
    say(step="archives sharing content")
    own = ids & {r[0] for r in conn.execute("SELECT file_id FROM archives")}
    if cover is not None:
        say(step="archive coverage")
        cover.finish(conn, skip=own)
        archives = own  # an archive removed or put back is worked out whole
    else:
        archives = archives_sharing(conn, ids, progress=say) | own
    if archives:
        say(step="archive coverage")
        refresh_coverage(conn, _threshold(s), only=archives, progress=say)
    say(step="")


def _track(conn, ctx: RunContext, file_ids: set[int]):
    """Read what the page totals count of the files this job will touch
    (totals.ChangeTotals). None when that fails: the worker then counts all."""
    from .. import totals

    try:
        return totals.ChangeTotals(conn, file_ids)
    except sqlite3.Error:
        log.exception("change %s: could not read the files for the page totals", ctx.action_id)
        return None


def _cover(conn, ctx: RunContext, file_ids: set[int]):
    """Read the coverage of the archive members that share content with the
    files this job will touch (archive_index.CoverageChange). None when that
    fails: every archive sharing content is then worked out again."""
    from .. import totals
    from ..archive_index import CoverageChange

    try:
        ctx.status.set(step="reading archive coverage")
        return CoverageChange(conn, totals._with_members(conn, set(file_ids)), _threshold(db.get_settings(conn)))
    except sqlite3.Error:
        log.exception("change %s: could not read the archives' coverage", ctx.action_id)
        return None
    finally:
        ctx.status.set(step="")


def _finish_totals(conn, ctx: RunContext, track, job_type: str) -> None:
    """Move the saved page totals by what the job changed, in place of a
    recount of the whole index (minutes on an array disk)."""
    if track is None:
        return
    ctx.status.set(phase="totals", step="by what changed")
    try:
        ctx.totals_patched = track.finish(conn, job_type, ctx.job_id)
    except sqlite3.Error:
        log.exception("change %s: could not update the page totals in place", ctx.action_id)
    ctx.status.set(step="")


def _ids(conn, sql: str, ids: set[int], extra: tuple = ()) -> set[int]:
    """Run ``sql`` over ``ids`` in chunks: each ``{0}`` becomes a list of
    placeholders for the chunk (SC5), after the ``extra`` parameters."""
    out: set = set()
    lst = list(ids)
    for i in range(0, len(lst), 400):
        chunk = lst[i:i + 400]
        q = sql.format(",".join("?" * len(chunk)))
        out.update(r[0] for r in conn.execute(q, [*extra, *(chunk * sql.count("{0}"))]))
    return out


def _values(conn, ids: set[int], kind: str) -> set[bytes]:
    return _ids(conn, "SELECT value FROM hashes WHERE kind = ? AND file_id IN ({0})", ids, (kind,))


def _touched(conn, action_id: int, status: str) -> set[int]:
    return {r[0] for r in conn.execute("SELECT file_id FROM action_items WHERE action_id = ? AND status = ?",
                                       (action_id, status))}


def _journal_connection(path: Path) -> sqlite3.Connection:
    """A change job's connection: each commit reaches the disk before the next
    file is touched, so a power cut cannot take back a journal entry for a file
    already moved (WAL with synchronous=NORMAL may lose the last commits; issue #69)."""
    conn = db.connect(path)
    conn.execute("PRAGMA synchronous=FULL")
    return conn


def _record_done(conn, a, it, note: str, made_dirs: list[str]) -> None:
    """The item is done on disk: say so in the journal and the index, together."""
    with db.Tx(conn):
        conn.execute("UPDATE action_items SET status = 'done', note = ?, made_dirs = ?, done_at = ? "
                     "WHERE action_id = ? AND seq = ?",
                     (note, json.dumps(made_dirs), time.time(), a["id"], it["seq"]))
        if a["kind"] == "move":
            _index_moved(conn, it["file_id"], it["dst_path"])
            if it["quarantine"]:
                _index_stat(conn, it["file_id"], it["dst_path"])
        elif a["mode"] == "hardlink":
            _index_stat(conn, it["file_id"], it["src_path"])
        else:
            conn.execute("UPDATE files SET state = 'gone' WHERE id = ?", (it["file_id"],))
            if it["method"] in ARCHIVE_METHODS:
                _set_members_state(conn, it["file_id"], "gone")


def _ino(path: str) -> tuple[int, int] | None:
    try:
        st = os.lstat(path)
    except OSError:
        return None
    return (st.st_dev, st.st_ino)


def _set_status(conn, a, it, status: str, note: str) -> None:
    conn.execute("UPDATE action_items SET status = ?, note = ? WHERE action_id = ? AND seq = ?",
                 (status, note, a["id"], it["seq"]))


def reconcile(conn: sqlite3.Connection, a, mnt: Path) -> int:
    """Finish the items a run left 'running': the disk may or may not have
    changed before it stopped (a crash, a forced stop, a power cut). Each one
    is looked at on disk and either recorded as done, put back as it was, or
    left to run again. Returns how many were looked at (issue #69)."""
    items = conn.execute("SELECT * FROM action_items WHERE action_id = ? AND status = 'running'",
                         (a["id"],)).fetchall()
    for it in items:
        try:
            _reconcile_item(conn, a, it, mnt)
        except (Skip, OSError) as e:
            _set_status(conn, a, it, "failed", f"interrupted, and could not be checked again: {e}")
    return len(items)


def _reconcile_item(conn, a, it, mnt: Path) -> None:
    src = it["src_path"]
    _inside(src, mnt)
    later = "interrupted; finished when checked again"
    pkg = _pkg()
    if a["kind"] == "move":
        dst = it["dst_path"]
        _inside(dst, mnt)
        if it["quarantine"]:
            q = it["quarantine"]
            tmp = dst + ".deedoop-partial"
            if os.path.lexists(tmp):
                _unlink(tmp, missing_ok=True)  # deedoop's own half-written copy
            if _ino(dst) is None:
                _set_status(conn, a, it, "pending", "copy")
            elif _ino(src) is not None and _ino(q) is None:
                # verify dst actually holds the same verified copy before moving src to quarantine
                _matches(src, it["size"], it["mtime_ns"])
                _matches(dst, it["size"], it["mtime_ns"])
                if pkg._hash_file(src, it["size"], it["mtime_ns"]) != pkg._hash_file(dst, it["size"], it["mtime_ns"]):
                    raise Skip("the file at the destination does not match the original")
                _inside(q, mnt)
                if not writable.current(mnt).same_folder(src, q):
                    raise Skip("the quarantine is not in the same writable folder")
                made_q = _makedirs(q)
                try:
                    pkg._rename_noclobber(src, q)
                except BaseException:
                    _rmdirs(made_q)
                    raise
                _record_done(conn, a, it, "copied and checked; original in quarantine (" + later + ")", made_q)
            elif _ino(src) is None:
                _matches(dst, it["size"], it["mtime_ns"])
                _record_done(conn, a, it, "copied and checked; original in quarantine (" + later + ")", [])
            else:
                _set_status(conn, a, it, "failed", "interrupted: the original, its copy and the quarantine all hold "
                                                   "a file; nothing was changed")
            return
        s_ino, d_ino = _ino(src), _ino(dst)
        if d_ino is None:
            _set_status(conn, a, it, "pending", "")
        elif s_ino is None:
            _record_done(conn, a, it, later, [])
        elif s_ino == d_ino:  # linked to its new name, the old one not yet removed
            _unlink(src)
            _record_done(conn, a, it, later, [])
        else:
            _set_status(conn, a, it, "pending", "")  # runs again; the taken destination makes it skip
        return
    if a["mode"] == "delete":
        if _ino(src) is None:
            _record_done(conn, a, it, "deleted (" + later + ")", [])
        else:
            _set_status(conn, a, it, "pending", "")
        return
    q = it["dst_path"]
    _inside(q, mnt)
    s_ino, q_ino = _ino(src), _ino(q)
    if a["mode"] == "hardlink":
        k_ino = _ino(it["keep_path"]) if it["keep_path"] else None
        if q_ino is None:
            _set_status(conn, a, it, "pending", "")
        elif s_ino is None:
            # moved to the quarantine, the link never made: put the original back
            pkg._rename_noclobber(q, src)
            _set_status(conn, a, it, "skipped", "interrupted before the hardlink was made; put back as it was")
        elif s_ino == k_ino:
            _record_done(conn, a, it, "now a hardlink to the kept copy; original in quarantine (" + later + ")", [])
        elif s_ino == q_ino:  # half-way through the move to the quarantine: undo it
            _unlink(q)
            _set_status(conn, a, it, "pending", "")
        else:
            _set_status(conn, a, it, "failed", "interrupted: another file is at its place; the original is in "
                                               "the quarantine")
        return
    if q_ino is None:
        _set_status(conn, a, it, "pending", "")
    elif s_ino is None:
        _record_done(conn, a, it, later, [])
    elif s_ino == q_ino:  # linked into the quarantine, its old name not yet removed
        _unlink(src)
        _record_done(conn, a, it, later, [])
    else:
        _set_status(conn, a, it, "pending", "")


WAITING_REFRESH = 30.0  # seconds: changes queued from the web UI while this one runs are seen this soon


def run_action(ctx: RunContext) -> dict:
    pkg = _pkg()
    conn = _journal_connection(ctx.db_path)
    try:
        a = conn.execute("SELECT * FROM actions WHERE id = ?", (ctx.action_id,)).fetchone()
        if a is None:
            raise ChangeError("No such action")
        pkg.require_open(conn, ctx.mnt)
        conn.execute("UPDATE actions SET state = 'running' WHERE id = ?", (a["id"],))
        pre_ids = {r[0] for r in conn.execute(
            "SELECT file_id FROM action_items WHERE action_id = ? AND status IN ('pending', 'running')", (a["id"],))}
        track = _track(conn, ctx, pre_ids)
        cover = _cover(conn, ctx, pre_ids)
        pkg.reconcile(conn, a, ctx.mnt)  # items an earlier run left half-way (issue #69)
        items = conn.execute("SELECT * FROM action_items WHERE action_id = ? AND status = 'pending' ORDER BY seq",
                             (a["id"],)).fetchall()
        total = conn.execute("SELECT COUNT(*) FROM action_items WHERE action_id = ?", (a["id"],)).fetchone()[0]
        done = total - len(items)
        ctx.status.set(phase="changes", action=a["id"], todo=total, done=done, current="")
        state = "done"
        w, w_at = pkg.waiting(conn, other_than=a["id"]), time.monotonic()
        _SET_CHECKS.clear()  # a resumed run checks its Takeouts again
        paranoid = bool(db.get_settings(conn)["paranoid_checks"])
        try:
            for it in items:
                ctx.control.checkpoint()
                if time.monotonic() - w_at > WAITING_REFRESH:
                    w, w_at = pkg.waiting(conn, other_than=a["id"]), time.monotonic()
                ctx.status.set(current=it["src_user"], done=done)
                # Journal first, then the disk (issue #69): a crash or power cut
                # between the two leaves the item 'running', and the next run, Undo
                # or emptying of the quarantine looks at both paths to finish it.
                conn.execute("UPDATE action_items SET status = 'running' WHERE action_id = ? AND seq = ?",
                             (a["id"], it["seq"]))
                try:
                    if a["kind"] == "move":
                        res = pkg._move(it, ctx.mnt, ctx.control)
                    elif it["method"] in ARCHIVE_METHODS:
                        res = pkg._remove_archive(conn, it, a["mode"], ctx.mnt, ctx.control, w)
                    else:
                        res = pkg._remove(it, a["mode"], ctx.mnt, ctx.control, w, ctx.status, paranoid)
                    _record_done(conn, a, it, res.get("note", ""), res.get("made_dirs", []))
                except Stopped:
                    # stopped before anything on disk changed (every checkpoint comes first)
                    conn.execute("UPDATE action_items SET status = 'pending' WHERE action_id = ? AND seq = ?",
                                 (a["id"], it["seq"]))
                    raise
                except Skip as e:
                    conn.execute("UPDATE action_items SET status = 'skipped', note = ? WHERE action_id = ? AND seq = ?",
                                 (str(e), a["id"], it["seq"]))
                except OSError as e:
                    log.warning("change failed for %s: %s", it["src_path"], e)
                    conn.execute("UPDATE action_items SET status = 'failed', note = ? WHERE action_id = ? AND seq = ?",
                                 (f"{e.strerror or e}", a["id"], it["seq"]))
                done += 1
                ctx.status.set(done=done)
        except Stopped:
            state = "stopped"
            raise
        except Exception:
            state = "failed"
            raise
        finally:
            ctx.status.set(phase="group", current="")
            pkg._refresh_groups(conn, _touched(conn, a["id"], "done"), say=ctx.status.set, track=track, cover=cover)
            _finish_totals(conn, ctx, track, "action")
            conn.execute("UPDATE actions SET finished_at = ? WHERE id = ?", (time.time(), a["id"]))
            counts = pkg._finish(conn, a["id"], state)
            if a["plan_id"]:
                from .. import plans

                plans.recheck(conn, a["plan_id"])
        return {"action": a["id"], **counts}
    finally:
        conn.close()


def _running_seqs(conn: sqlite3.Connection, action_id: int) -> dict[int, int]:
    return {r["seq"]: r["file_id"] for r in conn.execute(
        "SELECT seq, file_id FROM action_items WHERE action_id = ? AND status = 'running'", (action_id,))}


def _reconciled_done(conn: sqlite3.Connection, action_id: int, running: dict[int, int]) -> set[int]:
    if not running:
        return set()
    marks = ",".join("?" * len(running))
    return {r[0] for r in conn.execute(
        f"SELECT file_id FROM action_items WHERE action_id = ? AND status = 'done' AND seq IN ({marks})",  # noqa: S608 - "?" placeholders only (SC5)
        [action_id, *running])}


def run_undo(ctx: RunContext) -> dict:
    pkg = _pkg()
    conn = _journal_connection(ctx.db_path)
    try:
        a = conn.execute("SELECT * FROM actions WHERE id = ?", (ctx.action_id,)).fetchone()
        pkg.require_open(conn, ctx.mnt)
        if a["mode"] == "delete":
            raise ChangeError("Deleted files cannot be restored")
        running = _running_seqs(conn, a["id"])
        pre_items = conn.execute(
            "SELECT seq, file_id FROM action_items WHERE action_id = ? AND status IN ('done', 'running')",
            (a["id"],)).fetchall()
        if ctx.seqs is not None:
            wanted = set(ctx.seqs)
            pre_ids = {r["file_id"] for r in pre_items if r["seq"] in wanted} | set(running.values())
        else:
            pre_ids = {r["file_id"] for r in pre_items}
        track = _track(conn, ctx, pre_ids)
        cover = _cover(conn, ctx, pre_ids)
        pkg.reconcile(conn, a, ctx.mnt)  # an interrupted run's items first (issue #69)
        reconciled_done = _reconciled_done(conn, a["id"], running)
        items = conn.execute("SELECT * FROM action_items WHERE action_id = ? AND status = 'done' ORDER BY seq DESC",
                             (a["id"],)).fetchall()
        if ctx.seqs is not None:
            wanted = set(ctx.seqs)
            items = [it for it in items if it["seq"] in wanted]
        ctx.status.set(phase="undo", action=a["id"], todo=len(items), done=0)
        undone = failed = 0
        restored: set[int] = set(reconciled_done)  # regroup reconciled items and what this run put back
        try:
            for n, it in enumerate(items, 1):
                ctx.control.checkpoint()
                ctx.status.set(current=it["src_user"], done=n - 1)
                try:
                    pkg._undo_item(conn, a, it, ctx.mnt)
                except (Skip, OSError) as e:
                    failed += 1
                    conn.execute("UPDATE action_items SET note = ? WHERE action_id = ? AND seq = ?",
                                 (f"{UNDO_FAILED}{e}", a["id"], it["seq"]))
                    continue
                undone += 1
                restored.add(it["file_id"])
                with db.Tx(conn):
                    conn.execute("UPDATE action_items SET status = 'undone', note = 'restored' WHERE action_id = ? "
                                 "AND seq = ?", (a["id"], it["seq"]))
                    if a["kind"] == "move":
                        _index_moved(conn, it["file_id"], it["src_path"])
                        if it["quarantine"]:
                            _index_stat(conn, it["file_id"], it["src_path"])
                    else:
                        conn.execute("UPDATE files SET state = 'present' WHERE id = ?", (it["file_id"],))
                        if it["method"] in ARCHIVE_METHODS:
                            _set_members_state(conn, it["file_id"], "present")
                        if a["mode"] == "hardlink":
                            _index_stat(conn, it["file_id"], it["src_path"])
        finally:
            ctx.status.set(phase="group", current="")
            pkg._refresh_groups(conn, restored, say=ctx.status.set, track=track, cover=cover)
            _finish_totals(conn, ctx, track, "undo")
            left = conn.execute("SELECT COUNT(*) FROM action_items WHERE action_id = ? AND status = 'done'",
                                (a["id"],)).fetchone()[0]
            if left == 0:
                conn.execute("UPDATE actions SET undone_at = ? WHERE id = ?", (time.time(), a["id"]))
            pkg._finish(conn, a["id"], "undone" if left == 0 else None)
            if a["plan_id"]:
                from .. import plans

                plans.recheck(conn, a["plan_id"])
        return {"undone": undone, "failed": failed}
    finally:
        conn.close()


def _undo_item(conn, a, it, mnt: Path) -> None:
    pkg = _pkg()
    src = it["src_path"]
    _inside(src, mnt)
    _writable(src, mnt)
    if a["kind"] == "move":
        dst = it["dst_path"]
        _matches(dst, it["size"], it["mtime_ns"])
        if it["quarantine"]:
            q = it["quarantine"]
            if not os.path.lexists(q):
                raise Skip("the original is no longer in quarantine")
            _makedirs(src)
            pkg._rename_noclobber(q, src)
            _unlink(dst)
        else:
            _makedirs(src)
            pkg._rename_noclobber(dst, src)
        _rmdirs(json.loads(it["made_dirs"] or "[]"))
        return
    q = it["dst_path"]
    if not os.path.lexists(q):
        raise Skip("the file is no longer in quarantine")
    if a["mode"] == "hardlink":
        try:
            ls = os.lstat(src)
        except FileNotFoundError:
            ls = None
        if ls is not None:
            places = [p for p in (it["keep_path"],) if p]
            if it["keep_id"] is not None:
                r = conn.execute(
                    "SELECT r.path, f.dir, f.name FROM files f JOIN roots r ON r.id = f.root_id "
                    "WHERE f.id = ? AND f.state = 'present' AND f.container_id = 0",
                    (it["keep_id"],),
                ).fetchone()
                if r is not None and (now := _join(r["path"], r["dir"], r["name"])) not in places:
                    places.append(now)
            kept_stats = []
            for kp in places:
                try:
                    kept_stats.append(os.lstat(kp))
                except FileNotFoundError:
                    pass
            if not kept_stats:
                raise Skip("the hardlink could not be verified because the kept copy is gone")
            if not any((ls.st_dev, ls.st_ino) == (ks.st_dev, ks.st_ino) for ks in kept_stats):
                raise Skip("the hardlink was replaced by another file")
            _unlink(src)
    _makedirs(src)
    pkg._rename_noclobber(q, src)
    _rmdirs(json.loads(it["made_dirs"] or "[]"))


def run_purge(ctx: RunContext) -> dict:
    """Delete an action's quarantined files for good."""
    pkg = _pkg()
    conn = _journal_connection(ctx.db_path)
    try:
        a = conn.execute("SELECT * FROM actions WHERE id = ?", (ctx.action_id,)).fetchone()
        pkg.require_open(conn, ctx.mnt)
        running = _running_seqs(conn, a["id"])
        track = _track(conn, ctx, set(running.values())) if running else None
        cover = _cover(conn, ctx, set(running.values())) if running else None
        pkg.reconcile(conn, a, ctx.mnt)  # an interrupted run's items first (issue #69)
        reconciled_done = _reconciled_done(conn, a["id"], running)
        if reconciled_done:
            ctx.status.set(phase="group", current="")
            pkg._refresh_groups(conn, reconciled_done, say=ctx.status.set, track=track, cover=cover)
            _finish_totals(conn, ctx, track, "purge")
        items = conn.execute("SELECT * FROM action_items WHERE action_id = ? AND status = 'done' ORDER BY seq",
                             (a["id"],)).fetchall()
        purged = kept = 0
        roots = set()
        ctx.status.set(phase="purge", action=a["id"], todo=len(items), done=0, current="")
        paranoid = bool(db.get_settings(conn)["paranoid_checks"])
        try:
            for n, it in enumerate(items):
                ctx.control.checkpoint()
                ctx.status.set(done=n)
                q = it["quarantine"] or (it["dst_path"] if a["kind"] == "remove" else "")
                if not q or f"/{QUARANTINE_DIR}/{a['id']}/" not in q:
                    continue
                try:
                    _inside(q, ctx.mnt)
                except Skip:
                    continue
                if not writable.current(ctx.mnt).writable(q):
                    continue  # its folder is no longer writable: left for a later purge
                ctx.status.set(current=it["src_user"] or it["src_path"])
                if why := pkg._still_kept_elsewhere(conn, a, it, q, ctx, paranoid):
                    kept += 1
                    conn.execute("UPDATE action_items SET note = ? WHERE action_id = ? AND seq = ?",
                                 (KEPT_BACK + why, a["id"], it["seq"]))
                    continue
                try:
                    _unlink(q, missing_ok=True)
                except Skip:
                    continue
                purged += 1
                roots.add(q.split(f"/{QUARANTINE_DIR}/")[0] + f"/{QUARANTINE_DIR}")
                conn.execute("UPDATE action_items SET status = 'purged' WHERE action_id = ? AND seq = ?",
                             (a["id"], it["seq"]))
            ctx.status.set(done=len(items))
        finally:
            sp = pkg.safepath
            for r in roots:  # remove the emptied folders, never anything with files left in it
                top = f"{r}/{a['id']}"
                for d, _subdirs, _files in sorted(os.walk(top, topdown=False), key=lambda x: -len(x[0])):
                    try:
                        sp.rmdir(d)
                    except OSError:
                        pass
                try:
                    sp.rmdir(r)
                except OSError:
                    pass
            ctx.status.set(current="")
            left = conn.execute(
                "SELECT 1 FROM action_items WHERE action_id = ? AND status IN ('done', 'running') "
                "AND (quarantine != '' OR (? = 'remove' AND dst_path != '')) LIMIT 1",
                (a["id"], a["kind"]),
            ).fetchone()
            if left is None:  # any remaining item keeps the change's quarantine (and its Undo) open
                conn.execute("UPDATE actions SET purged_at = ? WHERE id = ?", (time.time(), a["id"]))
            pkg._finish(conn, a["id"])
        return {"purged": purged, "kept": kept} if kept else {"purged": purged}
    finally:
        conn.close()


def _still_kept_elsewhere(conn, a, it, q: str, ctx: RunContext, paranoid: bool = False) -> str:
    """Before a quarantined copy is deleted for good: "" when the copy you
    kept is still there and unchanged (size and date: the scan's hash is
    trusted), else why not (rule SC2: never lose the last copy). In paranoid
    mode both files are read again too."""
    pkg = _pkg()
    if a["kind"] == "move" and it["quarantine"]:
        try:
            qs = _matches(q, it["size"], it["mtime_ns"])
        except Skip as e:
            return f"the file in the quarantine: {e}"
        dst = it["dst_path"]
        try:
            ds = _matches(dst, it["size"], it["mtime_ns"])
        except Skip as e:
            return f"the moved copy: {e}"
        if (qs.st_dev, qs.st_ino) == (ds.st_dev, ds.st_ino):
            return "it is the same file as the moved copy"
        if not paranoid:
            return ""
        on_bytes = _checking(ctx.status, it["size"] * 2)
        try:
            qa = pkg._hash_file(q, it["size"], it["mtime_ns"], ctx.control.checkpoint, on_bytes)
            da = pkg._hash_file(dst, it["size"], it["mtime_ns"], ctx.control.checkpoint, on_bytes)
            if qa != da:
                return "the two copies are no longer identical"
            return ""
        except Skip as e:
            return str(e)
        except OSError as e:
            return f"could not read the two copies again: {e.strerror or e}"
        finally:
            if ctx.status is not None:
                ctx.status.set(step="")
    if a["kind"] != "remove" or a["mode"] != "quarantine" or it["keep_id"] is None:
        return ""  # an archive, a hardlink (checked when linked), a same-disk move, or no copy kept by your choice
    try:
        qs = _matches(q, it["size"], it["mtime_ns"])
    except Skip as e:
        return f"the file in the quarantine: {e}"
    # The kept copy where it was, or where the index says it is now (Organize
    # may have moved it), with the size and date it had when it was hashed.
    places = [it["keep_path"]]
    r = conn.execute("SELECT r.path, f.dir, f.name FROM files f JOIN roots r ON r.id = f.root_id "
                     "WHERE f.id = ? AND f.state = 'present' AND f.container_id = 0", (it["keep_id"],)).fetchone()
    if r is not None and (now := _join(r["path"], r["dir"], r["name"])) != places[0]:
        places.append(now)
    size, mtime = it["keep_size"], it["keep_mtime"]
    why = ""
    for path in places:
        try:
            ks = _matches(path, size, mtime)
        except Skip as e:
            why = f"the copy you kept: {e}"
            continue
        if (qs.st_dev, qs.st_ino) == (ks.st_dev, ks.st_ino):
            return "it is the same file as the copy you kept"
        if not paranoid or it["method"] not in CHECKED_METHODS:
            return ""
        try:
            _verify_same(it, ctx.control, src=q, keep=path, keep_size=size, keep_mtime=mtime, status=ctx.status)
            return ""
        except Skip as e:
            why = str(e)
        except OSError as e:
            why = f"could not read the two copies again: {e.strerror or e}"
    return why
