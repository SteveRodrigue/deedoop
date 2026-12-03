"""The per-disk scan progress table keeps its column widths while a scan runs.
(Found live, 2026-12-03: the columns jumped every second as the file being read
changed length, which looked broken.)"""

import re
from pathlib import Path

import deedoop.web as web

STATIC = Path(web.__file__).parent / "static/style.css"
STATUS = Path(web.__file__).parent / "templates/_status.html"


def _rules(css: str, selector: str) -> str:
    return " ".join(m.group(1) for m in re.finditer(re.escape(selector) + r"\s*\{([^}]*)\}", css))


def test_disks_table_has_fixed_columns_and_tabular_numbers():
    css = STATIC.read_text()
    table = _rules(css, "table.disks")
    assert "table-layout: fixed" in table and "tabular-nums" in table
    for col in ("dc-disk", "dc-state", "dc-walked", "dc-new", "dc-progress"):
        assert re.search(r"width:\s*\d+px", _rules(css, f"table.disks .{col}")), col
    head = re.search(r'<table class="disks">.*?</thead>', STATUS.read_text(), re.S).group(0)
    for col in ("dc-disk", "dc-state", "dc-walked", "dc-new", "dc-progress", "dc-current"):
        assert f'class="{col}' in head, col


def test_current_file_is_cut_with_an_ellipsis_and_shown_whole_on_hover():
    css = STATIC.read_text()
    assert "text-overflow: ellipsis" in _rules(css, ".path") and "nowrap" in _rules(css, ".path")
    assert "direction: rtl" in _rules(css, ".path.tail")  # keeps the end of the path in view
    cell = re.search(r'<td class="path tail hide-phone"[^>]*>.*?</td>', STATUS.read_text()).group(0)
    assert 'title="{{ d.current }}"' in cell and "d.current | tail" in cell


def test_phone_keeps_three_fixed_columns():
    css = STATIC.read_text()
    phone = css[css.rindex("table.disks { min-width: 0; }") - 200:]
    assert "@media (max-width: 640px)" in phone
    assert re.search(r"table.disks .dc-disk \{ width: \d+%", phone)
