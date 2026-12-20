"""The scan card's stage table: one row per disk, one column per stage
(control.stage_grid, _stages.html), read from the job's progress in memory."""

import re
from pathlib import Path

import jinja2

from deedoop import engine
from deedoop.control import STAGE_SETUP, STAGES, progress_view
from deedoop.web.app import HERE
from deedoop.web.context import human_bytes
from tests.test_queue import fake_scan

PLAN = ["walk", "hash_image", "archives", "hash_partial", "group"]


def live(**over):
    """A scan's progress like scan #46: disk1 in Archives, disk2 through every stage."""
    base = {
        "per_disk": True, "plan": PLAN, "phase": "archives", "active": 7200.0, "disks_order": ["disk1", "disk2"],
        "disk_times": {"disk1": {"walk": 6840.0, "hash_image": 33120.0},
                       "disk2": {"walk": 2880.0, "hash_image": 600.0, "hash_partial": 1080.0}},
        "disks": {
            "disk1": {"pos": 2, "phase": "archives", "busy": True, "phase_active": 3600.0, "todo_bytes": 1000,
                      "done_bytes": 79, "todo_files": 10, "walked_bytes": 4_000_000_000_000},
            "disk2": {"pos": 4, "state": "finished", "empty": ["archives"], "walked_bytes": 10},
        },
    }
    base.update(over)
    return base


def states(grid):
    return {r["disk"]: [c["state"] for c in r["cells"]] for r in grid["rows"]}


def test_each_disk_shows_where_it_is_in_every_stage():
    v = progress_view(live(), 0.0)
    g = v["grid"]
    assert [s["title"] for s in g["stages"]] == ["Walk", "Photos", "Archives", "Quick hash", "Group"]
    assert states(g) == {"disk1": ["done", "done", "run", "wait", "wait"],
                         "disk2": ["done", "done", "none", "done", "ready"]}
    d1 = g["rows"][0]["cells"]
    assert d1[0]["took"] == "1 h 54 min" and d1[2]["pct"] == 7.9 and d1[2]["of"] == "of 1.0 KB"
    assert [s["all_disks"] for s in g["stages"]] == [False, False, False, True, False]
    # The line over the table says who works on what, and who waits for Group.
    assert v["summary"] == "1 of 2 disks working · disk1 in Archives · disk2 is ready for Group"
    assert v["working_stages"] == ["Archives"]


def test_a_catch_up_a_search_and_an_error_show_as_such():
    lv = live()
    lv["disks"]["disk2"] = {"pos": 3, "phase": "hash_partial", "busy": True, "catch_up": True, "phase_active": 0.0}
    g = progress_view(lv, 0.0)["grid"]
    assert g["rows"][1]["cells"][3] == {"state": "run", "pct": None, "catch_up": True, "of": ""}
    lv["disks"]["disk2"] = {"pos": 3, "finding": "hash_partial", "finding_no": 4, "finding_since": 0.0}
    assert states(progress_view(lv, 0.0)["grid"])["disk2"][3] == "find"
    lv["disks"]["disk2"] = {"pos": 2, "failed": "Archives: OSError: bad disk", "state": "stopped by an error"}
    assert states(progress_view(lv, 0.0)["grid"])["disk2"] == ["done", "done", "failed", "done", "wait"]


def test_group_runs_once_every_disk_is_through_the_queue():
    lv = live(per_disk=False, phase="group", todo=4, done=1, unit="steps", phase_active=0.0)
    for d in lv["disks"].values():
        d.update(busy=False, phase=None)
    g = progress_view(lv, 0.0)["grid"]
    assert [c["state"] for c in g["rows"][0]["cells"]][-1] == "run"
    # A stage a disk never reached (disk1 did not get to Quick hash here) had nothing to read.
    assert states(g)["disk1"][3] == "none"


def test_the_queue_notes_a_stage_a_disk_had_nothing_for(tmp_path):
    def worker(ctx, disk, phase, rows, settings):
        return len(rows)

    def rows(c, d):  # only disk1 has anything; disk2 has no photos
        return [{"size": 1, "disk": "disk1"}] if d in (None, "disk1") else []

    scan, steps = fake_scan(tmp_path, ["disk1", "disk2"], ["hash_image"], worker, candidates=rows)
    engine.run_queue(scan, steps)
    disks = scan.ctx.status.raw()["disks"]
    assert disks["disk2"]["empty"] == ["hash_image"] and "empty" not in disks["disk1"]


def render(pv):
    env = jinja2.Environment(loader=jinja2.FileSystemLoader(HERE / "templates"), autoescape=True)
    env.filters["bytes"] = human_bytes
    return env.get_template("_stages.html").render(pv=pv, paused=False)


def test_every_stage_explains_itself_and_links_to_its_setup_switch():
    html = render(progress_view(live(plan=[*STAGES]), 0.0))
    for key, (title, about) in STAGES.items():
        tip = re.search(rf'id="stage-{key}">(.*?)</span></span>', html, re.S).group(1)
        assert title in tip and about.replace("'", "&#39;") in tip
        if key in STAGE_SETUP:
            assert f'href="/setup#{STAGE_SETUP[key][0]}"' in tip
        else:
            assert "Always runs." in tip
    assert 'aria-describedby="stage-walk"' in html
    assert "docs/scan-stages.md" in html  # how to read the table


def test_setup_has_every_anchor_the_table_links_to():
    setup = (HERE / "templates/setup.html").read_text()
    for anchor, _ in STAGE_SETUP.values():
        assert f'id="{anchor}"' in setup or 'id="scanner-{{ sc.key }}"' in setup and anchor.startswith("scanner-")


def test_the_doc_the_table_links_to_exists_with_its_pictures():
    docs = Path(__file__).resolve().parent.parent / "docs"
    text = (docs / "scan-stages.md").read_text()
    for title, _ in STAGES.values():
        assert f"| {title} |" in text
    for img in re.findall(r"\(images/([^)]+)\)", text):
        assert (docs / "images" / img).exists(), img
