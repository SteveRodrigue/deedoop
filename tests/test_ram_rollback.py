"""0.42's Index in RAM is gone (it brought a 12 GB Unraid server down): a
leftover from a save cut short is removed at start, the index is left alone."""

from deedoop.__main__ import _remove_ram_leftover


def test_a_save_cut_short_is_removed_and_the_index_kept(tmp_path):
    index = tmp_path / "deedoop.db"
    index.write_bytes(b"index")
    left = tmp_path / "deedoop.db.saving"
    left.write_bytes(b"half a copy")
    _remove_ram_leftover(index)
    assert not left.exists() and index.read_bytes() == b"index"
    _remove_ram_leftover(index)  # nothing left: nothing to do


def test_the_ram_setting_is_no_longer_read(monkeypatch, tmp_path):
    from deedoop import config

    monkeypatch.setenv("DEEDOOP_INDEX_RAM", str(tmp_path / "ram"))
    monkeypatch.setenv("DEEDOOP_CONFIG", str(tmp_path))
    cfg = config.load()
    assert cfg.db_path.parent == tmp_path and not hasattr(cfg, "index_ram")
