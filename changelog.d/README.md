# Changelog fragments

Every pull request that changes behaviour adds one file here, named after the
change (for example `writable-folders.md`), instead of editing the version or
`CHANGELOG.md`. Parallel pull requests then never conflict over them.

```markdown
---
bump: minor
---
One sentence for the person updating: what this change gives them.

### Added

- What is new, in the words of the screen.

### Fixed

- What was wrong, and what happens now.
```

- `bump` is `minor` for a new feature set and `patch` for a fix or a small
  improvement.
- The sections are Keep a Changelog's: Added, Changed, Deprecated, Removed,
  Fixed, Security. Use only the ones you need.
- Don't write a version or the pull request number: both are added when the
  pull request is merged.

When a pull request with fragments lands on `main`, CI runs
`scripts/release.py`: it takes the largest bump, sets the new version in
`pyproject.toml` and `deedoop/__init__.py`, adds one entry to `CHANGELOG.md`
with each fragment and its pull request number, deletes the fragments, builds
and pushes the image with that version, and commits the release to `main`.

`python scripts/release.py --check` validates the fragments (the tests do too);
`python scripts/release.py --dry-run` prints the entry the next release adds.
