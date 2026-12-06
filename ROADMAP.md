# Roadmap

What may come next for deedoop. Nothing here is promised or scheduled; the order
can change after testing on a real array. What has shipped is in
[CHANGELOG.md](CHANGELOG.md).

## Next

- Nothing planned right now. Ideas from testing on a real array land here.

## Later

- **Other versions of the same song.** Free more space from music by finding
  near-duplicate songs that re-encode matching misses: leading silence, other
  lengths, remasters and compilation copies. First by widening matching on the
  fingerprints deedoop already has (offline), then, opt-in, by looking songs up
  on AcoustID and MusicBrainz so copies of the same recording pair up and
  untagged songs get names. Pitch:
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
