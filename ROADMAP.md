# Roadmap

What may come next for deedoop. Nothing here is promised or scheduled; the order
can change after testing on a real array. What has shipped is in
[CHANGELOG.md](CHANGELOG.md).

## Next

- **A smaller index, part 2** (a 12.7 GB index on a large library, December 2026; part 1
  trimmed the similar-photo pairs). Left, by size on that index:
  - The old similar-photo pairs (~7 GB), set aside unused as
    `similar_pairs_old` instead of dropped: SQLite drops a table or index in
    one step that reads all of it and cannot be paced (12+ hours through
    /mnt/user on a large server, 2026-12-16). Getting the space back means a
    paced copy of everything else into a fresh file, then a swap: needs about
    6 GB free and a few hours. No second database for now (maintainer's decision).
  - Millions of similar-photo pairs: a group of look-alike shots pairs every
    photo with every other (3.75M pairs to review). Keeping each photo's few
    closest matches would cap both the queue and the space. Changes how Review
    works: needs the maintainer's decision.
  - Folder names are stored twice per file (the files table and its path
    index, ~2 GB): a table of folders would keep each once, but its upgrade
    rewrites every file row.
  - The quick hashes already saved for files inside archives (~0.5 GB, no
    longer written) and the photos' pHash/dHash, which sit in the hash lookup
    index that never reads them (~0.4 GB): removing either in place scatters
    small writes over the array, so it needs a cheap way first.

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
