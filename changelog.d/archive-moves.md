---
bump: minor
---
A Takeout or other archive you move or rename is no longer read again at its new place.

### Added

- An archive moved or renamed outside deedoop keeps its contents in the index: the scan finds it at its new place with the same bytes and the scan log says "moved here from …". Same bytes is told from the same file on the same disk, the archive's BLAKE3 (a tar's is now taken while it is read), or a zip's quick hash and signature (its central directory, read from the end of the file). Zips read before this get their signature on the next scan, in seconds each.
- Two disks never read two copies of the same archive at the same time: the second waits for the first, then takes its contents.

### Changed

- An archive no longer on disk stays in the index until the archive step of the scan has run, then is dropped ("archives no longer on disk dropped from the index").
