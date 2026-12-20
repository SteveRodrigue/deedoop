"""Writable folders: /mnt read-only, changes only in chosen read/write mounts."""

import os
import stat

import pytest

from deedoop import changes, config, db, safepath, writable
from tests.conftest import mountinfo as info
from tests.conftest import scan, write
from tests.test_changes import DATA, allow, fid, run


def test_parse_mountinfo():
    text = ("22 1 8:1 / / rw,relatime - ext4 /dev/sda1 rw\n"
            "40 22 0:5 /mnt /mnt ro,relatime master:1 - tmpfs tmpfs rw\n"
            "41 40 9:1 /Photos /mnt/disk1/My\\040Photos rw,noatime - xfs /dev/md1 rw\n"
            "42 40 0:44 / /mnt/user rw,nosuid - fuse.shfs shfs rw\n")
    got = writable.parse_mountinfo(text)
    assert [(m.point, m.rw, m.fstype) for m in got] == [
        ("/", True, "ext4"), ("/mnt", False, "tmpfs"), ("/mnt/disk1/My Photos", True, "xfs"),
        ("/mnt/user", True, "fuse.shfs")]


def test_only_chosen_folders_are_writable(unraid, mounts):
    m = str(unraid.mnt)
    mounts(info(m, ("", "ro", "tmpfs"), ("disk1", "ro", "xfs"), ("disk1/Photos", "rw", "xfs"),
                ("user", "rw", "fuse.shfs"), ("user0", "rw", "fuse.shfs")))
    wm = writable.current(m)
    assert wm.usable == [f"{m}/disk1/Photos"] and not wm.broad
    assert wm.writable(f"{m}/disk1/Photos/2019/a.jpg")
    assert not wm.writable(f"{m}/disk1/Docs/a.pdf")  # read-only disk mount
    assert not wm.writable(f"{m}/disk2/Photos/a.jpg")  # under the read-only /mnt
    assert not wm.writable(f"{m}/user/Photos/a.jpg")  # the share layer, even read-write
    unused = {f.path: f.reason for f in wm.folders if not f.ok}
    assert "share layer" in unused[f"{m}/user"] and "share layer" in unused[f"{m}/user0"]
    assert wm.mount_of(f"{m}/disk1/Photos/x") == f"{m}/disk1/Photos"


def test_whole_mnt_read_write_still_works_but_is_broad(unraid, mounts):
    m = str(unraid.mnt)
    mounts(info(m, ("", "rw", "tmpfs"), ("disk1", "rw", "xfs"), ("user", "rw", "fuse.shfs")))
    wm = writable.current(m)
    assert wm.broad and wm.writable(f"{m}/disk2/Photos/a.jpg") and not wm.writable(f"{m}/user/Photos/a.jpg")
    # Same disk, two mounts: a rename between them fails (EXDEV), so they are different folders.
    assert not wm.same_folder(f"{m}/disk1/a", f"{m}/disk2/a")
    assert wm.same_folder(f"{m}/disk1/a", f"{m}/disk1/b/c")
    # Empty or outside-/mnt paths never fall back to /mnt even when /mnt is broadly writable.
    assert wm.mount_of("") == ""
    assert wm.mount_of("/etc/passwd") == ""
    assert wm.folder_of("") is None
    assert wm.folder_of("/etc/passwd") is None
    assert not wm.same_folder(f"{m}/disk1/a", "")
    assert not wm.same_folder(f"{m}/disk1/a", "/etc/passwd")


def test_no_mount_table_means_mnt_is_one_folder(unraid, mounts):
    mounts("")
    wm = writable.current(unraid.mnt)
    assert wm.usable == [str(unraid.mnt)] and wm.broad


def test_quarantine_goes_to_the_top_of_a_writable_subfolder(unraid, conn, mounts):
    m = unraid.mnt
    write(m / "disk1/Photos/keep/a.bin", DATA)
    write(m / "disk2/Photos/Takeout/2019/a copy.bin", DATA)
    db.set_settings(conn, {"shares": ["Photos"]})
    scan(unraid)
    allow(conn)
    mounts(info(str(m), ("", "ro", "tmpfs"), ("disk2/Photos/Takeout", "rw", "xfs")))
    gid = conn.execute("SELECT id FROM groups WHERE method = 'exact'").fetchone()[0]
    changes.mark_group(conn, gid, fid(conn, "a.bin"))
    aid = changes.create_removal(conn, m, "quarantine")
    assert run(unraid, aid)["done"] == 1
    q = m / f"disk2/Photos/Takeout/.deedoop-quarantine/{aid}/2019/a copy.bin"
    assert q.read_bytes() == DATA  # same mount: a rename, not in the read-only share root
    assert not (m / "disk2/Photos/.deedoop-quarantine").exists()
    assert run(unraid, aid, changes.run_undo) == {"undone": 1, "failed": 0}
    assert (m / "disk2/Photos/Takeout/2019/a copy.bin").read_bytes() == DATA


def test_hardlink_needs_both_copies_in_one_writable_folder(unraid, conn, mounts):
    m = unraid.mnt
    write(m / "disk1/Photos/keep/a.bin", DATA)
    write(m / "disk1/Photos/old/a copy.bin", DATA)
    db.set_settings(conn, {"shares": ["Photos"]})
    scan(unraid)
    allow(conn)
    mounts(info(str(m), ("", "ro", "tmpfs"), ("disk1/Photos/old", "rw", "xfs")))
    gid = conn.execute("SELECT id FROM groups WHERE method = 'exact'").fetchone()[0]
    changes.mark_group(conn, gid, fid(conn, "a.bin"))
    assert changes.removal_preview(conn, m, "hardlink")["skips"] == {changes.SKIP_HARDLINK: {"files": 1,
                                                                                             "bytes": len(DATA)}}
    with pytest.raises(changes.ChangeError, match="same writable folder"):
        changes.create_removal(conn, m, "hardlink")
    assert changes.removal_preview(conn, m, "quarantine")["skipped"] == 0  # quarantine works there


def test_plan_copy_never_targets_the_share_layer(unraid, conn, mounts):
    from deedoop import plans, queries
    from deedoop.discovery import add_custom_root

    m = unraid.mnt
    write(m / "disks/usb/Backup/e.jpg", b"e" * 3000)
    db.set_settings(conn, {"shares": ["Photos"]})
    add_custom_root(conn, m, str(m / "disks/usb/Backup"))
    scan(unraid)
    allow(conn)
    mounts(info(str(m), ("", "ro", "tmpfs"), ("disks/usb/Backup", "rw", "vfat"), ("user", "rw", "fuse.shfs")))
    rid = conn.execute("SELECT id FROM roots WHERE share IS NULL").fetchone()[0]
    rows = queries.selection(conn, queries.BrowseFilter(loc=f"root:{rid}"))
    rule = plans.Rule("Photos/{name}")
    pid = plans.save(conn, "x", rule, {}, plans.preview(conn, m, rows, rule))
    with pytest.raises(changes.ChangeError, match="outside the writable folders"):
        changes.create_move(conn, m, pid)  # no disk holding Photos is writable: nothing goes to /mnt/user
    assert not (m / "user/Photos/e.jpg").exists()


def test_folders_follow_the_umask(tmp_path, monkeypatch):
    monkeypatch.setenv("DEEDOOP_UMASK", "002")
    assert config.umask() == 0o002 and config.folder_mode() == 0o775
    monkeypatch.setenv("DEEDOOP_UMASK", "nonsense")
    assert config.folder_mode() == 0o777
    monkeypatch.delenv("DEEDOOP_UMASK")
    old = os.umask(0o022)
    try:
        safepath.mkdir(str(tmp_path / "q"), config.folder_mode())
    finally:
        os.umask(old)
    assert stat.S_IMODE(os.stat(tmp_path / "q").st_mode) == 0o777  # Unraid's default, whatever the process umask


def test_setup_lists_the_writable_folders(unraid, conn, mounts):
    from tests.test_web import make_client

    m = unraid.mnt
    write(m / "disk1/Photos/a.bin", DATA)
    db.set_settings(conn, {"shares": ["Photos"]})
    scan(unraid)
    mounts(info(str(m), ("", "ro", "tmpfs"), ("disk1/Photos", "rw", "xfs"), ("user", "rw", "fuse.shfs")))
    with make_client(unraid) as client:
        r = client.get("/setup")
        assert f"{m}/disk1/Photos</span> <span class=\"pill ok\">writable" in r.text
        assert "Unraid share layer" in r.text and "whole of" not in r.text
        assert f"{m}/disk2/Photos" in r.text  # the helper lists the other disk path to add
    mounts(info(str(m), ("", "rw", "tmpfs")))
    with make_client(unraid) as client:
        assert "The whole of" in client.get("/setup").text
