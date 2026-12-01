---
bump: patch
---
Archives that were already read are no longer opened again by mistake, and the scan log says why one is.

### Fixed

- A disk that comes back after a reboot with another device number (btrfs and ZFS hand them out when they mount) no longer makes every file on it look changed: its archives are not opened again and its files keep their hashes.
- An archive read to the end is no longer lost when the index is busy while its contents are saved: saving waits and tries again, so a long Takeout zip is not read a second time by the next scan.

### Changed

- The scan log says why an archive is opened again (for example after the photo EXIF bug fixed in 0.26.1).
