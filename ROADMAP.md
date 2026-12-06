# Roadmap

What may come next for deedoop. Nothing here is promised or scheduled; the order
can change after testing on a real array. What has shipped is in
[CHANGELOG.md](CHANGELOG.md).

## Next

- **Progress for work outside jobs.** Compacting the index and the start-up
  steps (folding a large write-ahead log, upgrading the database) say what they
  are doing while they run, not only when they finish: a "deedoop itself" entry
  on the Log page and a heartbeat in the container log. Follows the job log's
  progress lines.

## Later

- **Name songs and pair other releases (online, opt-in).** Other versions of a
  song are found offline since December 2026. Next, opt-in: look songs up on
  AcoustID and MusicBrainz so copies of the same recording pair up even when
  their fingerprints differ, and untagged songs get names. Pitch:
  [docs/pitches/song-identification.md](docs/pitches/song-identification.md).
- **Community Applications package.** A public Unraid template so deedoop can be
  installed from Community Applications.
- **Python 3.15.** The image moved to Python 3.14 in December 2026. Python 3.15
  waits for `pybcj` and `inflate64` (used by `py7zr` for 7z archives) to publish
  wheels for it; until then the image would need a compiler to build them.

## Not yet

- **Publishing.** The repository and the `ghcr.io/steverodrigue/deedoop` image stay
  private until deedoop has been tested on a live array. Until then it is
  installed from the template in this repository
  ([docs/install-unraid.md](docs/install-unraid.md)), and there is no Community
  Applications submission and no GitHub release.
