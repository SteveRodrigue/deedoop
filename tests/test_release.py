"""The changelog fragments and the merge-time release (scripts/release.py)."""

import datetime as dt
import importlib.util
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("release", ROOT / "scripts" / "release.py")
release = importlib.util.module_from_spec(_spec)
sys.modules["release"] = release  # dataclasses look their module up here
_spec.loader.exec_module(release)

CHANGELOG = """# Changelog

Intro text.

## [0.24.0] - 2026-11-30

Older entry.
"""


def _repo(tmp_path: Path) -> Path:
    (tmp_path / "deedoop").mkdir()
    (tmp_path / "changelog.d").mkdir()
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "deedoop"\nversion = "0.24.0"\n'
                                             '[tool.ruff]\ntarget-version = "py312"\n')
    (tmp_path / "deedoop" / "__init__.py").write_text('"""deedoop."""\n\n__version__ = "0.24.0"\n')
    (tmp_path / "CHANGELOG.md").write_text(CHANGELOG)
    (tmp_path / "changelog.d" / "README.md").write_text("not a fragment\n")
    return tmp_path


def _frag(root: Path, name: str, text: str) -> Path:
    p = root / "changelog.d" / name
    p.write_text(text)
    return p


def test_every_fragment_in_the_repo_is_valid():
    release.fragments(ROOT)  # raises FragmentError on a bad one


def test_release_takes_the_largest_bump_and_writes_everything(tmp_path):
    root = _repo(tmp_path)
    _frag(root, "a-fix.md", "---\nbump: patch\npr: 61\n---\nA fix.\n\n### Fixed\n\n- It works now.\n")
    _frag(root, "b-feature.md", "---\nbump: minor\npr: 62\n---\nA feature.\n\n### Added\n\n- A thing.\n\n"
                                "### Fixed\n\n- Another fix.\n")
    assert release.release(root, today=dt.date(2026, 12, 1)) == "0.25.0"

    assert 'version = "0.25.0"' in (root / "pyproject.toml").read_text()
    assert 'target-version = "py312"' in (root / "pyproject.toml").read_text()
    assert '__version__ = "0.25.0"' in (root / "deedoop" / "__init__.py").read_text()
    log = (root / "CHANGELOG.md").read_text()
    new = log.index("## [0.25.0] - 2026-12-01")
    assert log.index("Intro text.") < new < log.index("## [0.24.0]")
    assert "A fix. ([#61](https://github.com/SteveRodrigue/deedoop/pull/61))" in log
    assert "A feature. ([#62](https://github.com/SteveRodrigue/deedoop/pull/62))" in log
    # One heading per section, in Keep a Changelog order, holding both fragments' lines.
    entry = log[new:log.index("## [0.24.0]")]
    assert entry.count("### Fixed") == 1
    assert entry.index("### Added") < entry.index("### Fixed")
    assert "- It works now.\n- Another fix." in entry
    assert sorted(p.name for p in (root / "changelog.d").iterdir()) == ["README.md"]


def test_no_fragments_changes_nothing(tmp_path):
    root = _repo(tmp_path)
    assert release.release(root) is None
    assert (root / "CHANGELOG.md").read_text() == CHANGELOG
    assert '"0.24.0"' in (root / "pyproject.toml").read_text()


def test_patch_and_major_bumps():
    assert release.bumped("0.24.3", "patch") == "0.24.4"
    assert release.bumped("0.24.3", "minor") == "0.25.0"
    assert release.bumped("0.24.3", "major") == "1.0.0"


def test_dry_run_changes_nothing(tmp_path, capsys):
    root = _repo(tmp_path)
    _frag(root, "x.md", "---\nbump: patch\npr: 5\n---\nSmall.\n\n### Changed\n\n- Wording.\n")
    assert release.release(root, dry_run=True) == "0.24.1"
    assert "## [0.24.1]" in capsys.readouterr().out
    assert (root / "CHANGELOG.md").read_text() == CHANGELOG
    assert (root / "changelog.d" / "x.md").exists()


@pytest.mark.parametrize("text, problem", [
    ("No header.\n\n### Added\n\n- x\n", "must start"),
    ("---\nbump: huge\n---\nS.\n\n### Added\n\n- x\n", "bump must be"),
    ("---\nbump: minor\nversion: 1.0.0\n---\nS.\n\n### Added\n\n- x\n", "unknown header"),
    ("---\nbump: minor\n---\n### Added\n\n- x\n", "summary"),
    ("---\nbump: minor\n---\nS.\n", "at least one section"),
    ("---\nbump: minor\n---\nS.\n\n## [0.25.0]\n\n### Added\n\n- x\n", "headings"),
    ("---\nbump: minor\n---\nS.\n\n### Improved\n\n- x\n", "headings"),
])
def test_bad_fragments_are_refused(tmp_path, text, problem):
    root = _repo(tmp_path)
    _frag(root, "bad.md", text)
    with pytest.raises(release.FragmentError, match=problem):
        release.fragments(root)


@pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed here (CI's release job has it)")
def test_pr_number_comes_from_the_merge_commit(tmp_path):
    root = _repo(tmp_path)

    def git(*args):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                       cwd=root, check=True, capture_output=True)

    git("init", "-q", "-b", "main")
    git("add", "-A")
    git("commit", "-qm", "start")
    git("checkout", "-qb", "feature")
    _frag(root, "feature.md", "---\nbump: minor\n---\nNew.\n\n### Added\n\n- x\n")
    git("add", "-A")
    git("commit", "-qm", "Add the feature")
    git("checkout", "-q", "main")
    git("merge", "--no-ff", "-qm", "Merge pull request #77 from someone/feature", "feature")

    assert release.release(root) == "0.25.0"
    assert "New. ([#77](https://github.com/SteveRodrigue/deedoop/pull/77))" in (root / "CHANGELOG.md").read_text()


@pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed here (CI's release job has it)")
def test_pr_number_prefers_squash_pr_over_referenced_issue(tmp_path):
    root = _repo(tmp_path)

    def git(*args):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                       cwd=root, check=True, capture_output=True)

    git("init", "-q", "-b", "main")
    git("add", "-A")
    git("commit", "-qm", "start")
    frag = _frag(root, "fix.md", "---\nbump: patch\n---\nFix bug.\n\n### Fixed\n\n- Fixed.\n")
    git("add", "-A")
    git("commit", "-qm", "Fix #67 (#102)")

    assert release.merged_pr(root, frag) == 102
