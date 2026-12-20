#!/usr/bin/env python3
"""Turn the changelog fragments in changelog.d/ into a release.

Pull requests never touch the version or the top of CHANGELOG.md, so two of them
can't conflict there. Each adds one fragment, changelog.d/<name>.md:

    ---
    bump: minor
    ---
    One sentence for the person updating: what this change gives them.

    ### Added

    - ...

`bump` is `minor` (a new feature set) or `patch` (a fix or a small improvement);
`major` is accepted for 1.0 and later. The sections are Keep a Changelog's.

On every push to main, CI runs this script on the latest main. When there are
fragments it takes the largest bump, writes the new version to pyproject.toml and
deedoop/__init__.py, adds one CHANGELOG.md entry with every fragment (and the
pull request number that added it, found from the merge commit), and deletes the
fragments. CI then builds the image with that version and pushes the commit.

    python scripts/release.py           make the release in the working tree
    python scripts/release.py --check   only validate the fragments (no changes)
    python scripts/release.py --dry-run print the entry it would add
"""

from __future__ import annotations

import argparse
import datetime as dt
import re
import subprocess  # noqa: S404, TID251 -- CI-only release script, not in the image: reads git log for PR numbers
import sys
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REPO_URL = "https://github.com/SteveRodrigue/deedoop"
BUMPS = ("patch", "minor", "major")
# Keep a Changelog's order.
SECTIONS = ("Added", "Changed", "Deprecated", "Removed", "Fixed", "Security")
FRONT = re.compile(r"\A---\n(?P<head>.*?)\n---\n(?P<body>.*)\Z", re.S)
VERSION_TOML = re.compile(r'^(version\s*=\s*")(\d+\.\d+\.\d+)(")', re.M)
VERSION_PY = re.compile(r'^(__version__\s*=\s*")(\d+\.\d+\.\d+)(")', re.M)


class FragmentError(ValueError):
    pass


@dataclass
class Fragment:
    path: Path
    bump: str
    summary: str
    sections: dict[str, str] = field(default_factory=dict)
    pr: int | None = None


def parse(path: Path) -> Fragment:
    text = path.read_text(encoding="utf-8").replace("\r\n", "\n")
    m = FRONT.match(text)
    if not m:
        raise FragmentError(f"{path.name}: must start with a '---' block holding 'bump: minor' or 'bump: patch'")
    head: dict[str, str] = {}
    for line in m["head"].splitlines():
        if line.strip():
            key, sep, value = line.partition(":")
            if not sep:
                raise FragmentError(f"{path.name}: bad header line {line!r}")
            head[key.strip().lower()] = value.strip()
    unknown = set(head) - {"bump", "pr"}
    if unknown:
        raise FragmentError(f"{path.name}: unknown header {', '.join(sorted(unknown))}")
    bump = head.get("bump", "")
    if bump not in BUMPS:
        raise FragmentError(f"{path.name}: bump must be one of {', '.join(BUMPS)}, not {bump!r}")
    pr = None
    if head.get("pr"):
        if not head["pr"].lstrip("#").isdigit():
            raise FragmentError(f"{path.name}: pr must be a number")
        pr = int(head["pr"].lstrip("#"))

    summary_lines: list[str] = []
    sections: dict[str, list[str]] = {}
    current: list[str] | None = None
    for line in m["body"].strip().splitlines():
        if line.startswith("#"):
            hm = re.fullmatch(r"### (\w+)\s*", line)
            if not hm or hm[1] not in SECTIONS:
                raise FragmentError(f"{path.name}: headings must be '### ' plus one of {', '.join(SECTIONS)}: {line!r}")
            current = sections.setdefault(hm[1], [])
        elif current is None:
            summary_lines.append(line)
        else:
            current.append(line)
    summary = "\n".join(summary_lines).strip()
    if not summary:
        raise FragmentError(f"{path.name}: needs a one-sentence summary before the first heading")
    bodies = {k: "\n".join(v).strip() for k, v in sections.items()}
    if not any(bodies.values()):
        raise FragmentError(f"{path.name}: needs at least one section (### Added, ### Fixed, ...)")
    return Fragment(path, bump, summary, {k: v for k, v in bodies.items() if v}, pr)


def fragments(root: Path = ROOT) -> list[Fragment]:
    folder = root / "changelog.d"
    paths = sorted(p for p in folder.glob("*.md") if p.name.lower() != "readme.md") if folder.is_dir() else []
    return [parse(p) for p in paths]


def merged_pr(root: Path, path: Path) -> int | None:
    """The pull request that added this fragment, from main's merge (or squash) commit subject."""
    cmd = ["git", "log", "--first-parent", "-m", "--diff-filter=A", "--format=%s", "-1", "--",
           str(path.relative_to(root))]
    try:
        # S603/S607: fixed git arguments, no shell, git from PATH as in CI; this script is not in the image (SC3).
        out = subprocess.run(cmd, cwd=root, capture_output=True, text=True,  # noqa: S603, S607 -- see above
                             check=True, timeout=30).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    m = re.search(r"Merge pull request #(\d+)", out) or re.search(r"\(#(\d+)\)\s*$", out)
    if m:
        return int(m[1])
    nums = re.findall(r"#(\d+)", out)
    return int(nums[-1]) if nums else None


def bumped(version: str, bump: str) -> str:
    major, minor, patch = (int(x) for x in version.split("."))
    if bump == "major":
        return f"{major + 1}.0.0"
    if bump == "minor":
        return f"{major}.{minor + 1}.0"
    return f"{major}.{minor}.{patch + 1}"


def current_version(root: Path = ROOT) -> str:
    m = VERSION_TOML.search((root / "pyproject.toml").read_text(encoding="utf-8"))
    if not m:
        raise SystemExit("no version in pyproject.toml")
    return m[2]


def entry(version: str, date: str, frags: list[Fragment]) -> str:
    out = [f"## [{version}] - {date}", ""]
    for f in frags:
        link = f" ([#{f.pr}]({REPO_URL}/pull/{f.pr}))" if f.pr else ""
        out += [f.summary + link, ""]
    for name in SECTIONS:
        parts = [f.sections[name] for f in frags if name in f.sections]
        if parts:
            out += [f"### {name}", "", "\n".join(parts), ""]
    return "\n".join(out)


def release(root: Path = ROOT, today: dt.date | None = None, dry_run: bool = False) -> str | None:
    frags = fragments(root)
    if not frags:
        return None
    for f in frags:
        if f.pr is None:
            f.pr = merged_pr(root, f.path)
    old = current_version(root)
    new = bumped(old, max((f.bump for f in frags), key=BUMPS.index))
    date = (today or dt.datetime.now(dt.UTC).date()).isoformat()
    text = entry(new, date, frags)
    if dry_run:
        print(text)
        return new

    changelog = root / "CHANGELOG.md"
    log = changelog.read_text(encoding="utf-8")
    first = re.search(r"^## \[", log, re.M)
    at = first.start() if first else len(log)
    changelog.write_text(log[:at].rstrip("\n") + "\n\n" + text + "\n" + log[at:], encoding="utf-8")
    for name, pattern in (("pyproject.toml", VERSION_TOML), ("deedoop/__init__.py", VERSION_PY)):
        p = root / name
        src, n = pattern.subn(rf"\g<1>{new}\g<3>", p.read_text(encoding="utf-8"), count=1)
        if n != 1:
            raise SystemExit(f"no version in {name}")
        p.write_text(src, encoding="utf-8")
    for f in frags:
        f.path.unlink()
    return new


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--check", action="store_true", help="only validate the fragments")
    ap.add_argument("--dry-run", action="store_true", help="print the entry, change nothing")
    args = ap.parse_args(argv)
    try:
        if args.check:
            print(f"{len(fragments())} changelog fragment(s) OK")
            return 0
        new = release(dry_run=args.dry_run)
    except FragmentError as exc:
        print(f"changelog.d: {exc}", file=sys.stderr)
        return 1
    if not new:
        print("no changelog fragments")
    elif not args.dry_run:
        print(f"released {new}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
