---
bump: minor
---
Duplicati backups are read in minutes instead of days, and still checked for duplicate files: deedoop reads each backup's own catalog instead of every 100 KB block.

### Added

- Archives screen: a **Backup sets** card for Duplicati backups. For each set it shows its versions and size, how much it shares with your other backup sets (or that it is a copy of another backup folder), files kept twice in it, files another backup also keeps, and files already on disk ("probably": same name, size and date; "surely": same SHA-256).
- A file deedoop reads in full anyway also gets a SHA-256 when a backup catalog lists a file of its size, so it can be matched with the backup surely.

### Changed

- Duplicati `dblock` volumes are read through their table of contents only (one seek and about 50 KB each), and `dlist` files once each, streamed with a fixed buffer. No row is written per block. The block rows an earlier version wrote for these volumes are removed as each volume is read again.
- Every archive (zip, tar, 7z) is now paced by the bytes read from the disk, not by the bytes it decompresses to, so compressed archives no longer wait for reads that never happen.
