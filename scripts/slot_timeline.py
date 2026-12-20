"""Draw how a scan's job queue fills its slots: docs/images/scan-slots.png.

    pip install playwright                 # dev only, as for screenshots.py
    python scripts/slot_timeline.py        # writes docs/images/scan-slots.png

It runs the real queue (``engine.run_queue``) over four fake disks with three
slots. Each job only sleeps, one hour of the example taking 0.03 s, so the
picture follows the engine's own rule, not a copy of it. The stage times are an
example shaped like a real first scan of a 4-disk array (disk1 and disk4 hold
hundreds of GB of backup archives), not measurements. Catch-up jobs are left
out: the fake jobs report no new files. docs/scan-stages.md explains it.
"""

import os
import sys
import tempfile
import threading
import time
from html import escape
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from deedoop import db, engine  # noqa: E402
from deedoop.control import Control, Status, stage_title  # noqa: E402

HOUR = 0.03  # seconds of sleep per hour of the example
SLOTS = 3
PHASES = ["walk", "hash_image", "hash_similar", "probe", "archives", "sidecars", "metadata",
          "hash_partial", "hash_full", "hash_stream", "fp_video", "fp_audio"]
# Hours per stage and disk; 0 = the disk has nothing for that stage.
HOURS = {
    "disk1": [1.9, 9.2, 4, 2.2, 205, 0, 0, 0, 0, 0, 0, 0],
    "disk2": [.8, 5.5, 2.7, 1.1, 0, 0, 3.2, .3, 2.7, 1.5, 6.3, .4],
    "disk3": [1.1, 7.8, 3.4, 2.9, .2, 0, 4, .4, 5.2, 2, 9.8, 1.2],
    "disk4": [.2, 0, 0, .1, 200, 0, 0, 0, 0, 0, 0, 0],
}
SHOW_HOURS = 60  # the chart's width; the two long Archives jobs run off its right edge


def run() -> list[tuple[str, str, float, float]]:
    """(disk, phase, start h, end h) of every job, from the real queue."""
    jobs, lock, t0 = [], threading.Lock(), [0.0]

    def worker(ctx, disk, phase, rows, settings):
        start = time.monotonic()
        time.sleep(HOURS[disk][PHASES.index(phase)] * HOUR)
        with lock:
            jobs.append((disk, phase, (start - t0[0]) / HOUR, (time.monotonic() - t0[0]) / HOUR))
        return 0  # no new files: no catch-up jobs

    def candidates(phase):
        i = PHASES.index(phase)
        return lambda c, disk: [{"size": 1, "disk": d} for d in HOURS if disk in (None, d) and HOURS[d][i]]

    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "slots.db"
        db.init(path)
        st = Status()
        st.reset(job=1, type="scan", phase="starting")
        st.set(per_disk=True, plan=[*PHASES, "group"])
        ctx = engine.ScanContext(path, Path(tmp), 1, Control(), st)
        conn = db.connect(path)
        settings = {"disk_mode": "parallel", "parallel_disks": SLOTS, "scan_pace": "full"}
        scan = engine.Scan(ctx, conn, settings, list(HOURS))
        steps = [engine.Step(p, candidates(p), worker) for p in PHASES]
        t0[0] = time.monotonic()
        engine.run_queue(scan, steps)
        conn.close()
    return jobs


def html(jobs) -> str:
    px, x0, lane = 17, 72, 50
    disks = list(HOURS)
    out = []
    for n, d in enumerate(disks):
        y = n * lane
        out.append(f'<div class="lbl" style="top:{y + 15}px">{d}</div>')
        mine = sorted((j for j in jobs if j[0] == d), key=lambda j: j[2])
        last = 0.0
        for _, phase, s, e in mine:
            if s - last > 0.3:  # had work left, but every slot was busy
                out.append(f'<div class="wait" style="left:{x0 + last * px:.0f}px;top:{y + 8}px;'
                           f'width:{(min(s, SHOW_HOURS) - last) * px:.0f}px"></div>')
            last = e
            w = (min(e, SHOW_HOURS) - s) * px
            cls = "job arch" if phase == "archives" else "job"
            label = stage_title(phase) + (f" · {e - s:.0f} h →" if e > SHOW_HOURS else "")
            out.append(f'<div class="{cls}" style="left:{x0 + s * px + 1:.0f}px;top:{y + 8}px;width:{w - 2:.0f}px">'
                       f'{escape(label) if w > 40 else ""}</div>')
        end = max(j[3] for j in mine)
        if end < SHOW_HOURS:
            out.append(f'<div class="note" style="left:{x0 + end * px + 8:.0f}px;top:{y + 16}px">'
                       'every stage done: ready for Group</div>')
    y = len(disks) * lane + 6
    out.append(f'<div class="lbl" style="top:{y + 5}px">slots busy</div>')
    marks = sorted({0.0} | {j[2] for j in jobs} | {j[3] for j in jobs})
    spans: list[list] = []  # [start, end, slots busy], runs of the same count merged
    for a, b in zip(marks, marks[1:], strict=False):
        if a >= SHOW_HOURS or b - a < 0.2:
            continue
        n = sum(1 for j in jobs if j[2] <= a + 0.05 and j[3] >= b - 0.05)
        if spans and spans[-1][2] == n:
            spans[-1][1] = b
        else:
            spans.append([a, b, n])
    for a, b, n in spans:
        out.append(f'<div class="busy b{n}" style="left:{x0 + a * px:.0f}px;top:{y}px;'
                   f'width:{(min(b, SHOW_HOURS) - a) * px:.0f}px">{n if (b - a) * px > 12 else ""}</div>')
    for h in range(0, SHOW_HOURS + 1, 6):
        out.append(f'<div class="tick" style="left:{x0 + h * px}px;top:{y + 32}px">{h} h</div>')
    height = y + 54
    css = (ROOT / "deedoop/web/static/style.css").as_uri()
    return f"""<!doctype html><html lang="en" data-theme="dark"><head><meta charset="utf-8">
<link rel="stylesheet" href="{css}"><style>
body {{ margin: 0; padding: 20px 24px; background: var(--card); width: {x0 + SHOW_HOURS * px + 60}px; }}
h1 {{ font-size: 16px; margin: 0 0 4px; }} p {{ margin: 0 0 14px; color: var(--muted); font-size: 13px; }}
.chart {{ position: relative; height: {height}px; font-size: 11.5px; }}
.chart > div {{ position: absolute; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }}
.lbl {{ left: 0; font-weight: 600; font-size: 13px; }} .note, .tick {{ color: var(--muted); }}
.job {{ height: 32px; line-height: 30px; box-sizing: border-box; padding: 0 5px; border: 1px solid var(--accent);
  background: color-mix(in srgb, var(--accent) 22%, transparent); }}
.job.arch {{ border-color: var(--warn); background: color-mix(in srgb, var(--warn) 22%, transparent); }}
.wait {{ height: 32px; background: repeating-linear-gradient(135deg, var(--line) 0 4px, transparent 4px 9px); }}
.busy {{ height: 24px; line-height: 24px; text-align: center; color: var(--ink); }}
.b1 {{ background: color-mix(in srgb, var(--accent) 25%, transparent); }}
.b2 {{ background: color-mix(in srgb, var(--accent) 45%, transparent); }}
.b3 {{ background: color-mix(in srgb, var(--accent) 70%, transparent); }}
.tick {{ border-left: 1px solid var(--muted); padding-left: 3px; height: 16px; }}
.key {{ display: flex; gap: 18px; margin-top: 10px; color: var(--muted); font-size: 12px; }}
.key i {{ display: inline-block; width: 18px; height: 10px; margin-right: 5px; vertical-align: -1px; }}
</style></head><body>
<h1>How the scan fills its slots</h1>
<p>The real job queue, simulated: {SLOTS} slots, 4 disks, example stage times (first {SHOW_HOURS} hours).</p>
<div class="chart">{"".join(out)}</div>
<div class="key"><span><i class="job" style="position:static;height:10px;padding:0"></i>a stage running</span>
<span><i class="job arch" style="position:static;height:10px;padding:0"></i>Archives</span>
<span><i class="wait" style="position:static;height:10px"></i>has stages left, but every slot is busy</span></div>
</body></html>"""


def main() -> None:
    from playwright.sync_api import sync_playwright

    page_html = html(run())
    out = ROOT / "docs/images/scan-slots.png"
    with tempfile.TemporaryDirectory() as tmp:
        f = Path(tmp) / "slots.html"
        f.write_text(page_html)
        exe = os.environ.get("CHROMIUM") or ("/opt/pw-browsers/chromium" if Path("/opt/pw-browsers/chromium").exists()
                                             else None)
        with sync_playwright() as p:
            browser = p.chromium.launch(executable_path=exe) if exe else p.chromium.launch()
            pg = browser.new_page(device_scale_factor=2, viewport={"width": 1300, "height": 200})
            pg.goto(f.as_uri())
            pg.screenshot(path=str(out), full_page=True)
            browser.close()
    print("wrote", out)


if __name__ == "__main__":
    main()
