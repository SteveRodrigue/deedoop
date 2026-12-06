---
bump: minor
---
Each archive's contents are read once: a second copy of the same Takeout is not opened, and a big archive a scan stopped partway through carries on from where it stopped.

### Added

- Two archive files with the same bytes (same size and BLAKE3 hash, or a hardlink) are read once: the second takes the first one's contents in the index, and the scan log says "the same file as …". The archive hashes this takes are kept, so the exact-copy steps do not read them again.
- A big archive is saved about once a minute while it is read, and when a scan is stopped. The next scan carries on from the file where it stopped ("carrying on from file N" in the scan log): a zip skips straight there, a tar streams past what is already saved without hashing it.

### Changed

- An archive read only partway shows as unreadable on the Archives screen and is never offered for removal until it is read to the end.
