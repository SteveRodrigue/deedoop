"""Regenerate the README screenshots in docs/images from a demo array.

Any pull request that changes how the UI looks refreshes these (see CLAUDE.md).

    pip install -e '.[dev]' playwright     # playwright is only needed here, not in the image
    python scripts/screenshots.py          # writes docs/images/*.png
    python scripts/screenshots.py --out /tmp/shots

It builds a small fake Unraid /mnt in a temporary folder (photos, Storage saver
copies, a Google Takeout zip, documents and WAV songs), scans it with the real
engine, then drives Chromium against the app in process: every browser request
is answered by a signed-in FastAPI TestClient, so no server or port is needed.
Set CHROMIUM to use another browser binary (default /opt/pw-browsers/chromium
when it exists, else Playwright's own).
"""

import argparse
import io
import os
import shutil
import subprocess  # noqa: TID251 -- dev-only screenshot script, not in the image: ffmpeg makes demo videos
import sys
import tempfile
import time
import wave
import zipfile
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFilter

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from deedoop import db  # noqa: E402
from deedoop.config import AppConfig  # noqa: E402
from deedoop.web.app import create_app  # noqa: E402
from deedoop.worker import Worker  # noqa: E402

BASE = "http://deedoop.local"
USER, PASSWORD = "admin", "demo password for screenshots"
DESKTOP = {"width": 1600, "height": 1125}
PHONE = {"width": 390, "height": 844}


# -- the demo array ----------------------------------------------------------------

def rr(r, lo: int, hi: int) -> int:
    return int(r.integers(lo, hi))


def landscape(seed: int, size=(2400, 1800)) -> Image.Image:
    """A photo-like landscape: sky gradient, sun, layered hills."""
    r = np.random.default_rng(seed)
    w, h = size
    top = [rr(r, 60, 200) for _ in range(3)]
    bottom = [rr(r, 150, 255) for _ in range(3)]
    im = Image.new("RGB", size)
    d = ImageDraw.Draw(im)
    for y in range(h):
        t = y / h
        d.line([(0, y), (w, y)], fill=tuple(int(a + (b - a) * t) for a, b in zip(top, bottom, strict=True)))
    sx, sy, sr = rr(r, w // 5, 4 * w // 5), rr(r, h // 12, h // 3), rr(r, w // 40, w // 18)
    d.ellipse((sx - sr, sy - sr, sx + sr, sy + sr), fill=(255, 240, 200))
    for layer in range(4):
        base = h * (0.55 + 0.12 * layer)
        col = tuple(max(0, c - 25 * layer) for c in (rr(r, 30, 110), rr(r, 80, 150), rr(r, 30, 90)))
        for _ in range(3):
            cx, rx, ry = rr(r, -w // 6, w), rr(r, w // 5, w // 2), rr(r, h // 8, h // 4)
            d.ellipse((cx - rx, base - ry, cx + rx, base + ry * 2), fill=col)
    return im.filter(ImageFilter.GaussianBlur(2))


def jpg(im: Image.Image, quality=92, scale=1.0) -> bytes:
    if scale != 1.0:
        im = im.resize((int(im.width * scale), int(im.height * scale)))
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=quality)
    return buf.getvalue()


def put(path: Path, data: bytes, days_ago: float = 0) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    t = time.time() - days_ago * 86400
    os.utime(path, (t, t))


def clip(size: int, pattern: str, ext: str, r) -> bytes:
    """A real video of about ``size`` bytes when ffmpeg is installed, so the
    shots show its frame; random bytes (a placeholder thumbnail) otherwise."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return r.bytes(size)
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / f"clip.{ext}"
        seconds = 20
        args = [ffmpeg, "-nostdin", "-v", "error", "-f", "lavfi", "-i", f"{pattern}:s=640x360", "-t", str(seconds),
                "-c:v", "mpeg4", "-b:v", str(size * 8 // seconds), str(out)]  # constants and a temp path only
        subprocess.run(args, check=True)  # noqa: S603 -- fixed arguments built above, no user input
        return out.read_bytes()


def versions(album: Path, radio: Path, days_ago: int) -> None:
    """An album track (FLAC) and its radio edit (MP3, a shorter intro and an
    earlier fade), made by ffmpeg when it is installed: a song whose notes
    never repeat, so only the right line-up of the two copies matches."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return
    note = "floor(mod(abs(sin(floor(t*3)*12.9898+5)*43758.5453),12))"
    for p in (album, radio):
        p.parent.mkdir(parents=True, exist_ok=True)
    base = [ffmpeg, "-nostdin", "-y", "-v", "error"]
    make = [*base, "-f", "lavfi", "-i", "anoisesrc=d=150:c=pink:seed=5:a=0.3", "-f", "lavfi", "-i",
            f"aevalsrc='0.5*sin(2*PI*t*(220*pow(2,{note}/12)))':d=150", "-filter_complex", "[0][1]amix=inputs=2",
            "-ar", "44100", "-ac", "2", "-metadata", "title=Lantern Song", "-metadata", "artist=Northbound",
            "-metadata", "album=Open Water", str(album)]
    edit = [*base, "-i", str(album), "-ss", "22", "-t", "95", "-c:a", "libmp3lame", "-b:a", "192k",
            "-metadata", "title=Lantern Song (radio edit)", str(radio)]
    for args in (make, edit):
        subprocess.run(args, check=True)  # noqa: S603 -- constants and demo paths only, no user input
    for p in (album, radio):
        t = time.time() - days_ago * 86400
        os.utime(p, (t, t))


def song(path: Path, freq: int, title: str, artist: str, album: str, seconds: int = 40) -> None:
    """A WAV song (two tones) with RIFF INFO tags; the same notes give the same audio stream."""
    t = np.arange(seconds * 22050) / 22050
    pcm = (0.3 * np.sin(2 * np.pi * freq * t) + 0.2 * np.sin(3 * np.pi * freq * t)) * 32767
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(22050)
        w.writeframes(pcm.astype("<i2").tobytes())
    info = b"INFO"
    for key, value in ((b"INAM", title), (b"IART", artist), (b"IPRD", album)):
        v = value.encode() + b"\0"
        v += b"\0" * (len(v) % 2)
        info += key + len(v).to_bytes(4, "little") + v
    data = bytearray(buf.getvalue()) + b"LIST" + len(info).to_bytes(4, "little") + info
    data[4:8] = (len(data) - 8).to_bytes(4, "little")
    put(path, bytes(data), 900)


def build_array(mnt: Path) -> None:
    shares = ("Photos", "Backups", "Takeout", "Documents", "Music", "Media")
    for share in shares:
        (mnt / "user" / share).mkdir(parents=True, exist_ok=True)
    (mnt / "user0").mkdir(parents=True, exist_ok=True)
    r = np.random.default_rng(7)

    # Photos: originals on disk1, backups of the phone on disk2, Storage saver copies in Takeout.
    for i, (day, num) in enumerate([("20190614", 112), ("20200101", 114), ("20210822", 87), ("20230704", 114),
                                    ("20230705", 9), ("20240212", 31), ("20240930", 55), ("20250418", 3)]):
        im = landscape(100 + i)
        name = f"IMG_{day}_000{num:03d}.jpg"
        original = jpg(im)
        put(mnt / f"disk1/Photos/{day[:4]}/{name}", original, 900 - i * 90)
        if i % 2 == 0:
            put(mnt / f"disk2/Backups/Pixel 4a/DCIM/{name}", original, 800 - i * 90)
            put(mnt / f"disk3/Backups/Old laptop/Pictures/{day[:4]}/{name}", original, 700 - i * 80)
        if i in (1, 3, 5):
            put(mnt / f"disk2/Backups/Pixel 4a/DCIM/{name[:-4]} (1).jpg", jpg(im, quality=85), 600)
            put(mnt / f"disk3/Takeout/Google Photos/Photos from {day[:4]}/{name}", jpg(im, 55, 0.5), 300)
            put(mnt / f"disk2/Backups/Old laptop/Pictures/{name}", jpg(im, 70, 0.25), 500)

    # Same photo, other metadata: a comment segment changes the bytes, not the pixels.
    for i, (day, num) in enumerate([("20190614", 112), ("20210822", 87), ("20240930", 55)]):
        original = (mnt / f"disk1/Photos/{day[:4]}/IMG_{day}_000{num:03d}.jpg").read_bytes()
        note = f"Edited on the old laptop #{i}".encode()
        tagged = original[:2] + b"\xff\xfe" + (len(note) + 2).to_bytes(2, "big") + note + original[2:]
        put(mnt / f"disk2/Backups/Old laptop/Pictures/Edited/IMG_{day}_{num:03d}_edit.jpg", tagged, 350)

    # A Google Takeout zip: one photo already on disk (Storage saver size), one new.
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("Takeout/Google Photos/Photos from 2024/IMG_20240212_000031.jpg", jpg(landscape(105), 55, 0.5))
        z.writestr("Takeout/Google Photos/Photos from 2024/IMG_20241225_000001.jpg", jpg(landscape(150), 80, 0.5))
        z.writestr("Takeout/Google Photos/Photos from 2019/IMG_20190614_000112.jpg", jpg(landscape(100)))
    put(mnt / "disk3/Takeout/takeout-20250301T101010Z-001.zip", buf.getvalue(), 200)

    # An older Takeout that was unzipped into disk3/Takeout: every file is on disk
    # byte for byte (100% exact), and one whose photo is on disk only recompressed
    # (100% exact or similar). The Archives screen offers to remove both.
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for f in sorted((mnt / "disk3/Takeout/Google Photos").rglob("*.jpg"))[:12]:
            z.writestr(str(f.relative_to(mnt / "disk3")), f.read_bytes())
    put(mnt / "disk3/Takeout/takeout-20231105T080000Z-001.zip", buf.getvalue(), 400)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("Takeout/Google Photos/Photos from 2019/IMG_20190614_000112.jpg", jpg(landscape(100), 70, 0.6))
    put(mnt / "disk3/Takeout/takeout-20220610T120000Z-001.zip", buf.getvalue(), 500)

    # Documents and installers: exact copies with other names, in other shares.
    docs = {
        "Documents/Taxes/2023 return.pdf": 1_400_000, "Documents/Manuals/NAS manual.pdf": 2_200_000,
        "Documents/House/Inspection report.pdf": 3_100_000, "Documents/Scans/passport-scan.png": 900_000,
        "Media/Installers/ubuntu-24.04-desktop-amd64.iso": 24_000_000,
        "Media/Home videos/2018 Christmas.mp4": 18_000_000, "Media/Home videos/Lake trip.mov": 12_500_000,
        "Media/Home videos/2009 Camping.avi": 11_000_000,
    }
    videos = {"mp4": "testsrc2=r=25", "mov": "testsrc=r=25", "avi": "smptehdbars=r=25"}
    for rel, size in docs.items():
        ext = rel.rsplit(".", 1)[-1]
        data = clip(size, videos[ext], ext, r) if ext in videos else r.bytes(size)
        share, rest = rel.split("/", 1)
        put(mnt / f"disk1/{rel}", data, 1000)
        stem, ext = os.path.splitext(Path(rest).name)
        put(mnt / f"disk2/Backups/Old laptop/{share}/{stem} (copy){ext}", data, 400)
        if size > 10_000_000:
            put(mnt / f"disk3/Backups/USB stick/{Path(rest).name}", data, 300)
    for i in range(6):
        data = r.bytes(rr(r, 60_000, 400_000))
        put(mnt / f"cache/Documents/Notes/note-{i:02d}.txt", data, 50)
        put(mnt / f"disk2/Backups/Old laptop/Documents/Notes/note-{i:02d} copy.txt", data, 450)

    # Music: the same recording with other tags, and a re-encoded copy.
    song(mnt / "disk1/Music/Northbound/Open Water/01 Harbour Lights.wav", 440, "Harbour Lights", "Northbound",
         "Open Water")
    song(mnt / "disk1/Music/Northbound/Open Water/02 Tidewater.wav", 523, "Tidewater", "Northbound", "Open Water")
    song(mnt / "disk2/Backups/Old laptop/Music/Harbour Lights.wav", 440, "Harbour Lights (album version)",
         "Northbound", "Best of")
    # Another version of the same song: the album track and its radio edit.
    versions(mnt / "disk1/Music/Northbound/Open Water/03 Lantern Song.flac",
             mnt / "disk2/Backups/Old laptop/Music/Radio/Lantern Song (radio edit).mp3", 600)


# -- the app in process ------------------------------------------------------------

def make_client(cfg: AppConfig):
    from fastapi.testclient import TestClient

    from deedoop import auth

    c = db.connect(cfg.db_path)
    try:
        if not auth.has_admin(c):
            auth.create_admin(c, USER, PASSWORD)
    finally:
        c.close()
    client = TestClient(create_app(cfg, worker=Worker(cfg)), base_url=BASE)
    client.app.state.monitor = DemoMonitor()
    client.__enter__()
    r = client.post("/login", data={"username": USER, "password": PASSWORD}, follow_redirects=False)
    if r.status_code != 303:
        raise SystemExit(f"sign-in failed: {r.status_code}")
    c = db.connect(cfg.db_path)
    try:
        client.headers["X-CSRF-Token"] = db.web(c).execute(
            "SELECT csrf FROM sessions ORDER BY created_at DESC LIMIT 1").fetchone()[0]
    finally:
        c.close()
    return client


MB = 1_000_000


class DemoMonitor:
    """The header's resource monitor with fixed numbers from a busy Unraid server,
    so the screenshots don't show this machine's load (resources.Monitor shape)."""

    DISKS = [("sdd", "disk 3", 81.4 * MB, 0, 72.0), ("sdb", "parity", 0, 0.4 * MB, 6.0),
             ("nvme0n1", "nvme0n1", 0.2 * MB, 1.2 * MB, 3.0)]
    READING = {
        "window": 3.0, "more_disks": 0, "idle_disks": 5, "disk_count": 8,
        "app": {"cpus": 8, "cpu_limited": False, "cpu_cores": 1.52, "cpu_pct": 19.0,
                "mem_used": 1_420_000_000, "mem_limit": 33_600_000_000, "mem_pct": 4.2,
                "read_bps": 81.2 * MB, "write_bps": 1.1 * MB},
        "host": {"cpus": 8, "cpu_pct": 27.0, "mem_total": 33_600_000_000, "mem_used": 9_800_000_000,
                 "mem_pct": 29.2, "read_bps": 81.6 * MB, "write_bps": 1.6 * MB},
        "disks": [{"name": n, "label": label, "read_bps": r, "write_bps": w, "busy_pct": b}
                  for n, label, r, w, b in DISKS],
    }
    READING["busiest"] = READING["disks"][0]

    def reading(self) -> dict:
        return self.READING

    def recent(self) -> dict:
        return self.READING


def wait_idle(client, timeout=600) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if client.get("/api/status").json()["active"] is None:
            return
        time.sleep(0.3)
    raise SystemExit("scan did not finish")


def duplicati_set(folder: Path, files: dict[str, bytes], stamps: tuple[str, ...], when: dict[str, str] | None = None,
                  block: int = 64 * 1024) -> None:
    """A Duplicati backup of ``files`` (source path -> bytes) in ``folder``, as
    Duplicati writes one: dblocks of ``block``-sized blocks named by their
    SHA-256, a dindex, one dlist per version (backups.py)."""
    import base64
    import hashlib
    import json

    manifest = json.dumps({"Version": 2, "Blocksize": block, "BlockHash": "SHA256", "FileHash": "SHA256"})
    blocks: dict[str, bytes] = {}
    entries: list[dict] = [{"type": "Folder", "path": "/source/"}]
    for path, data in files.items():
        for i in range(0, len(data), block):
            b = data[i:i + block]
            blocks[base64.urlsafe_b64encode(hashlib.sha256(b).digest()).decode()] = b
        entries.append({"type": "File", "path": path, "size": len(data),
                        "time": (when or {}).get(path, "20240101T120000Z"),
                        "hash": base64.b64encode(hashlib.sha256(data).digest()).decode()})
    names = sorted(blocks)
    for n, i in enumerate(range(0, len(names), 40)):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("manifest", manifest)
            for k in names[i:i + 40]:
                z.writestr(k, blocks[k])
        put(folder / f"duplicati-b{n:032x}.dblock.zip", buf.getvalue(), 30)
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("manifest", manifest)
        put(folder / f"duplicati-i{n:032x}.dindex.zip", buf.getvalue(), 30)
    for stamp in stamps:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("manifest", manifest)
            z.writestr("filelist.json", json.dumps(entries))
        put(folder / f"duplicati-{stamp}.dlist.zip", buf.getvalue(), 30)


def backup_sets_demo(client, work: Path) -> None:
    """Two Duplicati backups of the photos and documents, one of them copied
    to another disk, then a scan: the Archives screen's Backup sets card."""
    mnt = work / "mnt"
    photos = {f"/source/Photos/{p.parent.name}/{p.name}": p.read_bytes()
              for p in sorted((mnt / "disk1/Photos").rglob("*.jpg"))}
    docs = {f"/source/Documents/{p.relative_to(mnt / 'disk1/Documents')}": p.read_bytes()
            for p in sorted((mnt / "disk1/Documents").rglob("*.pdf"))}
    when = {k: time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(p.stat().st_mtime))
            for k, p in [*((f"/source/Photos/{p.parent.name}/{p.name}", p) for p in (mnt / "disk1/Photos").rglob("*.jpg")),
                         *((f"/source/Documents/{p.relative_to(mnt / 'disk1/Documents')}", p)
                           for p in (mnt / "disk1/Documents").rglob("*.pdf"))]}
    duplicati_set(mnt / "disk3/Backups/Duplicati/nas", {**photos, **docs},
                  ("20250101T020000Z", "20250201T020000Z", "20250301T020000Z"), when)
    duplicati_set(mnt / "disk2/Backups/Duplicati/photos-offsite", photos, ("20250115T030000Z",), when)
    for f in (mnt / "disk3/Backups/Duplicati/nas").iterdir():
        put(mnt / "disk2/Backups/Duplicati/nas-copy" / f.name, f.read_bytes(), 20)
    c = db.connect(work / "config/deedoop.db")
    try:
        db.set_settings(c, {"takeout_paths": [str(mnt / "user/Backups/Duplicati")]})
    finally:
        c.close()
    wait_idle(client)
    client.post("/scan/start")
    time.sleep(1)
    wait_idle(client)


def busy_scan(client, mnt: Path) -> None:
    """Start a slowed-down rescan so the status bar has something to show."""
    from deedoop.control import Control

    r = np.random.default_rng(11)
    for i in range(400):
        put(mnt / f"disk2/Backups/Old laptop/Documents/Inbox/scan-{i:03d}.pdf", r.bytes(20_000), 10)
    real = Control.checkpoint

    def slow(self) -> None:
        time.sleep(0.25)
        real(self)

    Control.checkpoint = slow  # type: ignore[method-assign]
    client.post("/scan/start")
    deadline = time.time() + 120
    while time.time() < deadline:
        s = client.get("/partials/jobbar").text
        if "working" in s and "%" in s:
            time.sleep(3)  # let the rate and ETA settle
            return
        time.sleep(0.5)


def prepare(work: Path):
    mnt = work / "mnt"
    build_array(mnt)
    cfg = AppConfig(config_dir=work / "config", mnt=mnt)
    db.init(cfg.db_path)
    c = db.connect(cfg.db_path)
    try:
        db.set_settings(c, {"shares": ["Photos", "Backups", "Takeout", "Documents", "Music", "Media"],
                            # No Takeout folder listed: the takeout-….zip is found by itself.
                            # The demo does not benchmark; keep its suggestion out of the README shots.
                            "bench_hint_dismissed": True})
    finally:
        c.close()
    # A connected Unraid with no parity check running (parity.py), so the README
    # shots don't carry the "can't see the array status" warning.
    varini = work / "emhttp" / "var.ini"
    varini.parent.mkdir()
    varini.write_text('mdResync="0"\nmdResyncPos="0"\nmdResyncAction="check P"\n')
    os.environ["DEEDOOP_UNRAID_VAR"] = str(varini)
    client = make_client(cfg)
    client.post("/scan/start")
    wait_idle(client)
    return client


def shoot(client, out: Path, work: Path, extra: bool = False, backups: bool = False) -> None:
    from playwright.sync_api import sync_playwright

    def forward(route, request):
        path = request.url[len(BASE):] or "/"
        headers = {k: v for k, v in request.headers.items() if k.lower() not in ("cookie", "host")}
        r = client.request(request.method, path, headers=headers, content=request.post_data_buffer,
                           follow_redirects=False)
        body = r.content
        if r.headers.get("content-type", "").startswith("text/html"):
            body = body.replace(str(work).encode(), b"")  # show /mnt/..., not the temporary folder
        headers = {k: v for k, v in r.headers.items() if k.lower() != "content-length"}
        route.fulfill(status=r.status_code, headers=headers, body=body)

    exe = os.environ.get("CHROMIUM") or ("/opt/pw-browsers/chromium" if Path("/opt/pw-browsers/chromium").exists()
                                         else None)
    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=exe) if exe else p.chromium.launch()

        def page(theme: str, viewport: dict, scale: int = 2, mobile: bool = False):
            ctx = browser.new_context(viewport=viewport, device_scale_factor=scale, is_mobile=mobile,
                                      has_touch=mobile, color_scheme=theme)
            ctx.add_init_script(f"try {{ localStorage.setItem('deedoop-theme', '{theme}') }} catch (e) {{}}")
            ctx.route(f"{BASE}/**", forward)
            return ctx, ctx.new_page()

        def snap(name: str, url: str, theme: str, viewport=DESKTOP, scale=1, mobile=False, scroll_to="",
                 click="", clip=None, focus=""):
            ctx, pg = page(theme, viewport, scale, mobile)
            pg.goto(BASE + url)
            pg.wait_for_load_state("networkidle")
            if click:
                pg.click(click)
            if scroll_to:
                pg.locator(scroll_to).first.evaluate("e => { const h = document.querySelector('header');"
                    " const top = h && getComputedStyle(h).position === 'sticky' ? h.offsetHeight : 0;"
                    " window.scrollTo(0, e.getBoundingClientRect().top + window.scrollY - top - 12); }")
                pg.wait_for_load_state("networkidle")
            if focus:  # keyboard focus opens a stage's explanation, as a hover or a tap does
                pg.locator(focus).focus()
            pg.evaluate("document.fonts.ready")
            pg.screenshot(path=str(out / name), clip=clip)
            ctx.close()
            print("wrote", out / name)

        if backups:  # only the Archives screen's Backup sets card (backups.py)
            backup_sets_demo(client, work)
            snap("backups-light.png", "/archives", "light", scroll_to="#backups")
            snap("backups-dark.png", "/archives", "dark", scroll_to="#backups")
            snap("backups-phone.png", "/archives", "light", PHONE, scale=2, mobile=True, scroll_to="#backups")
            browser.close()
            return
        snap("dashboard-light.png", "/", "light")
        busy_scan(client, work / "mnt")  # the rest show the status bar of a running scan
        snap("duplicates-dark.png", "/duplicates", "dark")
        snap("similar-light.png", "/duplicates?method=similar", "light")
        snap("phone-dark.png", "/duplicates?method=similar", "dark", PHONE, scale=2, mobile=True,
             scroll_to="details.group")
        # docs/scan-stages.md: the scan card's stage table, one stage's explanation open
        snap("scan-stages-dark.png", "/", "dark", scroll_to="#status", focus="table.stages .stage-name >> nth=1")
        if extra:  # the scan card's stage table and the table of the disks at work
            snap("stages-light.png", "/", "light", scroll_to="#status")
            snap("stages-dark.png", "/", "dark", scroll_to="#status")
            snap("stages-phone.png", "/", "light", PHONE, scale=2, mobile=True, scroll_to="table.stages")
            snap("stages-tip-phone.png", "/", "dark", PHONE, scale=2, mobile=True, scroll_to="table.stages",
                 focus="table.stages .stage-name >> nth=0")
            # A locked Remove button names the running job and links to its log.
            snap("job-wait-light.png", "/archives/remove", "light", scroll_to="#job-wait")
            snap("job-wait-dark.png", "/archives/remove", "dark", scroll_to="#job-wait")
            snap("job-wait-phone.png", "/archives/remove", "light", PHONE, scale=2, mobile=True, scroll_to="#job-wait")
        client.post("/scan/stop")
        if extra:  # page totals: the "As of" line and Setup's Recount totals card
            wait_idle(client)
            snap("totals-setup-light.png", "/setup", "light", scroll_to="#totals")
            snap("totals-setup-dark.png", "/setup", "dark", scroll_to="#totals")
            snap("totals-setup-phone.png", "/setup", "dark", PHONE, scale=2, mobile=True, scroll_to="#totals")
            snap("totals-dashboard-dark.png", "/", "dark")
            snap("totals-dashboard-phone.png", "/", "light", PHONE, scale=2, mobile=True)
        if extra:  # not in the README: screens for pull requests (video stills, archives, removing every copy)
            import sqlite3
            ids = dict(sqlite3.connect(work / "config/deedoop.db").execute(
                "SELECT name, id FROM files WHERE dir = 'Home videos' AND root_id IN "
                "(SELECT id FROM roots WHERE disk = 'disk1')"))
            avi = ids.get("2009 Camping.avi")
            snap("video-unplayable-dark.png", f"/file/{avi}", "dark")
            snap("video-unplayable-phone.png", f"/file/{avi}", "light", PHONE, scale=2, mobile=True)
            snap("archives-light.png", "/archives", "light")
            snap("archives-dark.png", "/archives", "dark")
            snap("archives-phone.png", "/archives", "light", PHONE, scale=2, mobile=True)
            snap("archive-remove-light.png", "/archives/remove", "light")
            snap("archive-remove-similar-dark.png", "/archives/remove?level=similar", "dark")
            # The header's resource monitor, opened.
            top = {"x": 700, "y": 0, "width": 900, "height": 420}
            snap("monitor-light.png", "/duplicates", "light", scale=2, click="#res > summary", clip=top)
            snap("monitor-dark.png", "/duplicates", "dark", scale=2, click="#res > summary", clip=top)
            snap("monitor-phone.png", "/duplicates", "dark", PHONE, scale=2, mobile=True, click="#res > summary")
            # Phones: the burger menu, closed and opened.
            snap("header-phone-light.png", "/duplicates", "light", PHONE, scale=2, mobile=True)
            snap("menu-phone-light.png", "/duplicates", "light", PHONE, scale=2, mobile=True, click="#menu-btn")
            snap("menu-phone-dark.png", "/duplicates", "dark", PHONE, scale=2, mobile=True, click="#menu-btn")
            dbc = sqlite3.connect(work / "config/deedoop.db")
            gid = dbc.execute("SELECT g.id FROM groups g WHERE g.method = 'exact' ORDER BY g.wasted DESC LIMIT 1"
                              ).fetchone()[0]
            snap("group-buttons-light.png", "/duplicates", "light", scroll_to=".group-actions")
            snap("review-remove-both-dark.png", "/review", "dark", scroll_to="form.decide")
            snap("review-remove-both-phone.png", "/review", "light", PHONE, scale=2, mobile=True,
                 scroll_to="form.decide")
            # Review's order menu (photos sorted largest first, songs and videos by name).
            client.post("/review/sort", data={"sort": "large"})
            snap("review-sort-light.png", "/review", "light", scroll_to=".review-sort")
            snap("review-sort-dark.png", "/review", "dark", scroll_to=".review-sort")
            snap("review-sort-phone.png", "/review", "dark", PHONE, scale=2, mobile=True, scroll_to=".review-sort")
            client.post("/review/sort", data={"sort": "name", "kind": "media"})
            snap("review-media-sort-light.png", "/review?kind=media", "light", scroll_to=".review-sort")
            snap("review-media-sort-phone.png", "/review?kind=media", "light", PHONE, scale=2, mobile=True,
                 scroll_to=".review-sort")
            client.post("/review/sort", data={"sort": "close"})
            client.post("/review/sort", data={"sort": "close", "kind": "media"})
            # Another version of a song (a radio edit), first in the songs and videos queue.
            client.post("/review/sort", data={"sort": "name", "kind": "media"})
            snap("review-other-version-light.png", "/review?kind=media", "light", scroll_to="[data-review]")
            snap("review-other-version-dark.png", "/review?kind=media", "dark", scroll_to="[data-review]")
            snap("review-other-version-phone.png", "/review?kind=media", "light", PHONE, scale=2, mobile=True,
                 scroll_to="[data-review]")
            client.post("/review/sort", data={"sort": "close", "kind": "media"})
            loose = ",".join(str(r[0]) for r in dbc.execute(
                "SELECT gm.file_id FROM group_members gm JOIN files f ON f.id = gm.file_id "
                "WHERE gm.group_id = ? AND f.container_id = 0", (gid,)))
            client.post(f"/marks/group/{gid}/all", data={"back": "/duplicates", "files": loose})
            snap("group-no-copy-kept-dark.png", "/duplicates", "dark")
            snap("changes-no-copy-kept-light.png", "/changes", "light")
            snap("changes-no-copy-kept-dark.png", "/changes", "dark")
            snap("changes-no-copy-kept-phone.png", "/changes", "dark", PHONE, scale=2, mobile=True,
                 scroll_to="#no-copy-kept")
            client.post("/marks/clear", data={"everything": "1"})
            # Unraid's parity check: Setup before var.ini is mounted, then a scan waiting for the check.
            worker = client.app.state.worker
            varini = work / "emhttp" / "var.ini"
            os.environ["DEEDOOP_UNRAID_VAR"] = str(work / "not-mounted" / "var.ini")
            worker._check_parity()
            snap("setup-parity-missing-light.png", "/setup", "light", scroll_to="#parity")
            snap("parity-missing-dashboard-light.png", "/", "light")
            snap("parity-missing-dashboard-dark.png", "/", "dark")
            snap("parity-missing-dashboard-phone.png", "/", "light", PHONE, scale=2, mobile=True)
            os.environ["DEEDOOP_UNRAID_VAR"] = str(varini)
            varini.write_text('mdResync="1953514552"\nmdResyncPos="815067104"\nmdResyncSize="1953514552"\n'
                              'mdResyncAction="check P"\n')
            worker._check_parity()
            client.post("/scan/start")
            snap("parity-dashboard-light.png", "/", "light")
            snap("parity-dashboard-dark.png", "/", "dark")
            snap("parity-dashboard-phone.png", "/", "dark", PHONE, scale=2, mobile=True)
            snap("parity-jobbar-light.png", "/duplicates", "light")
            snap("setup-parity-dark.png", "/setup", "dark", scroll_to="#parity")
            varini.write_text('mdResync="0"\nmdResyncPos="0"\nmdResyncAction="check P"\n')
            worker._check_parity()
            wait_idle(client)
            # Gentle's busy target and the benchmark proposal it gives (a made-up 4-disk result).
            import json
            import time
            solo = [182.4, 179.0, 176.3, 171.8]
            dbc.execute("INSERT INTO benchmarks(created_at, result) VALUES (?, ?)", (time.time(), json.dumps({
                "created_at": time.time(), "cpus": 8, "hash_mbps_1_thread": 1100.0, "hash_mbps_all_threads": 5200.0,
                "solo": [{"disk": f"disk{i + 1}", "mbps": v} for i, v in enumerate(solo)],
                "combos": [{"disks": [f"disk{j + 1}" for j in range(k)], "aggregate_mbps": a,
                            "sum_of_solo_mbps": round(sum(solo[:k]), 1), "efficiency": round(a / sum(solo[:k]), 2)}
                           for k, a in ((2, 355.2), (3, 420.6), (4, 431.0))],
                "skipped": [], "note": "2 disks read together kept at least 80% of their solo speed, so at full "
                                      "speed parallel mode with 2 disks should scan about 2x faster.",
                "proposal": {"disk_mode": "parallel", "parallel_disks": 2, "fastest_disks": 2, "hash_threads": 1,
                             "solo_mbps": solo, "capacity_mbps": 431.0, "hash_mbps": 5200.0, "cpus": 8}})))
            dbc.commit()
            # The CPU share tip as a container with Docker's default share sees it.
            from deedoop import pace
            cg = work / "cgroup"
            cg.mkdir(exist_ok=True)
            (cg / "cpu.weight").write_text("100\n")
            real_note = pace.cpu_share_note
            pace.cpu_share_note = lambda cgroup=cg: real_note(cgroup)
            snap("setup-pace-light.png", "/setup", "light", scroll_to="#scan-speed")
            snap("setup-pace-dark.png", "/setup", "dark", scroll_to="#scan-speed")
            snap("setup-pace-phone.png", "/setup", "dark", PHONE, scale=2, mobile=True, scroll_to="#scan-speed")
            snap("proposal-light.png", "/setup", "light", scroll_to="#proposal")
            snap("proposal-phone.png", "/setup", "light", PHONE, scale=2, mobile=True, scroll_to="#proposal")
            # Disk mode and Scan settings each end with their own Save settings button.
            snap("disk-mode-save-light.png", "/setup", "light", scroll_to="#scan-speed")
            snap("disk-mode-save-dark.png", "/setup", "dark", scroll_to="#scan-speed")
            snap("disk-mode-save-phone.png", "/setup", "dark", PHONE, scale=2, mobile=True, scroll_to="#scan-speed")
            snap("scan-settings-save-light.png", "/setup", "light", scroll_to="#scan-settings")
            pace.cpu_share_note = real_note
            # The job log's progress lines and heartbeats (heartbeat.py), as a long scan on two disks
            # and the Change after it write them: the demo's own jobs finish in seconds.
            snap("setup-job-log-light.png", "/setup", "light", scroll_to="#job-log")
            snap("setup-job-log-dark.png", "/setup", "dark", scroll_to="#job-log")
            snap("setup-job-log-phone.png", "/setup", "light", PHONE, scale=2, mobile=True, scroll_to="#job-log")
            jid = dbc.execute("INSERT INTO jobs(type, params, state, created_at, started_at, finished_at) "
                              "VALUES ('scan', '{}', 'done', ?, ?, ?)", (time.time(), time.time() - 5400,
                                                                         time.time())).lastrowid
            t0 = time.time() - 5400
            demo = [
                (0, "info", f"Scan #{jid} started"),
                (2, "info", "disk1: Full hashing likely duplicates (18,204 files, 1.9 TB)"),
                (2, "info", "disk2: Full hashing likely duplicates (9,880 files, 742.0 GB)"),
                (62, "progress", "disk1: Full hashing likely duplicates 0.4% (61 of 18,204 files, 7.6 GB of 1.9 TB), "
                                 "41.2 MB/s, about 4 h 10 min left, now /mnt/disk1/Photos/2019/IMG_2231.CR2"),
                (62, "progress", "disk2: Full hashing likely duplicates 1.1% (110 of 9,880 files, 8.2 GB of 742.0 GB), "
                                 "38.9 MB/s, about 1 h 32 min left, now /mnt/disk2/Backups/Old laptop/Music/"
                                 "Live 1998.flac"),
                (362, "progress", "disk1: Full hashing likely duplicates 5.8% (1,051 of 18,204 files, 110.2 GB of "
                                  "1.9 TB), 40.8 MB/s, about 1 h 32 min left, now /mnt/disk1/Videos/2014 Wedding.mkv"),
                (482, "progress", "disk2: Full hashing likely duplicates: paused while another program reads this "
                                  "disk (no progress for 2 min)"),
                (662, "progress", "disk1: Full hashing likely duplicates 11.6% (2,166 of 18,204 files, 220.4 GB of "
                                  "1.9 TB), 39.9 MB/s, about 1 h 16 min left, now /mnt/disk1/Takeout/"
                                  "takeout-20240611T101522Z-003.zip"),
                (782, "progress", "disk1: Full hashing likely duplicates: still on /mnt/disk1/Takeout/"
                                  "takeout-20240611T101522Z-003.zip (2 min on this file)"),
                (2410, "info", "disk2: Full hashing likely duplicates finished in 40 min (6 min of it waiting for "
                               "other programs to leave the disk)"),
                (4700, "info", "Building duplicate groups"),
                (4704, "info", "Building duplicate groups › exact copies: 4 s"),
                (4825, "progress", "Building duplicate groups › similar photos: a database query has been running "
                                   "for 2 min"),
                (5305, "warn", "Building duplicate groups › similar photos has run 10 min; the last time it took 31 s"),
                (5380, "info", "Building duplicate groups › similar photos: 11 min"),
                (5400, "info", "Finished in 1 h 30 min: 412 exact groups"),
            ]
            dbc.executemany("INSERT INTO scan_log(job_id, at, level, message) VALUES (?, ?, ?, ?)",
                            [(jid, t0 + at, level, msg) for at, level, msg in demo])
            dbc.commit()
            snap("log-progress-light.png", f"/log?job={jid}", "light")
            snap("log-progress-dark.png", f"/log?job={jid}", "dark")
            snap("log-progress-phone.png", f"/log?job={jid}", "light", PHONE, scale=2, mobile=True)
            # "deedoop itself": work outside any job, here a compaction of the index as it would log it.
            import logging
            clog = logging.getLogger("deedoop.compact")
            clog.warning("Compacting the index (9.1 GB, 2.9 GB of it free space): more than a quarter of it is free "
                         "space. Pages keep working; a scan or a saved form stops it, and it is tried again later.")
            for t in ("2 min", "5 min", "10 min"):
                clog.info("Compacting the index: still working (%s so far, write-ahead log %s)", t,
                          {"2 min": "1.2 GB", "5 min": "3.0 GB", "10 min": "5.9 GB"}[t])
            clog.warning("Index compacted in 13 min: 9.10 GB -> 6.20 GB")
            snap("log-itself-light.png", "/log?job=-1", "light")
            snap("log-itself-dark.png", "/log?job=-1", "dark")
            snap("log-itself-phone.png", "/log?job=-1", "light", PHONE, scale=2, mobile=True)
            # The Dashboard's "In quarantine" tile after a change moved two groups' copies there.
            client.post("/setup/changes", data={"allow_changes": "1", "quarantine_days": "30"})
            for gid, keep in dbc.execute(
                    "SELECT g.id, MIN(gm.file_id) FROM groups g JOIN group_members gm ON gm.group_id = g.id "
                    "JOIN files f ON f.id = gm.file_id WHERE g.method = 'exact' AND f.container_id = 0 "
                    "GROUP BY g.id ORDER BY g.wasted DESC LIMIT 2").fetchall():
                client.post("/marks/group", data={"group_id": gid, "keep": keep, "back": "/duplicates"})
            client.post("/changes/remove", data={"mode": "quarantine"})
            wait_idle(client)
            snap("quarantine-tile-light.png", "/", "light", scroll_to="#dash-tiles")
            snap("quarantine-tile-dark.png", "/", "dark", scroll_to="#dash-tiles")
            snap("quarantine-tile-phone.png", "/", "light", PHONE, scale=2, mobile=True, scroll_to="#quarantine-tile")
            # Getting files back: Undo on each History row, and Restore selected on the change's page.
            aid = dbc.execute("SELECT MAX(id) FROM actions").fetchone()[0]
            snap("undo-history-light.png", "/changes", "light", scroll_to="#history")
            snap("undo-history-dark.png", "/changes", "dark", scroll_to="#history")
            snap("undo-history-phone.png", "/changes", "light", PHONE, scale=2, mobile=True, scroll_to="#history")
            snap("restore-selected-light.png", f"/changes/{aid}", "light", scroll_to="#items")
            snap("restore-selected-dark.png", f"/changes/{aid}", "dark", scroll_to="#items")
            snap("restore-selected-phone.png", f"/changes/{aid}", "dark", PHONE, scale=2, mobile=True,
                 scroll_to="#items")
        browser.close()


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--out", type=Path, default=ROOT / "docs/images")
    ap.add_argument("--keep", action="store_true", help="keep the demo array and print where it is")
    ap.add_argument("--extra", action="store_true", help="also shoot screens that are not in the README")
    ap.add_argument("--backups", action="store_true", help="only the Archives screen's Backup sets card")
    args = ap.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="deedoop-demo-", delete=not args.keep) as tmp:
        work = Path(tmp)
        client = prepare(work)
        shoot(client, args.out, work, args.extra, args.backups)
        client.__exit__(None, None, None)
        if args.keep:
            print("demo array kept in", work)


if __name__ == "__main__":
    main()
