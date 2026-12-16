---
bump: patch
---
The upgrade that slimmed the similar-photo pairs no longer runs for hours or makes the whole server stop answering.

### Fixed

- The old similar-photo pairs are set aside instead of dropped. SQLite can only drop a table or an index in one step that reads all of it, and on an array disk through `/mnt/user` that ran for more than 12 hours with nothing able to slow it down. The upgrade picks up where an earlier one stopped and finishes with the new pairs' indexes. The old pairs keep their space in the index for now (about 7 GB).
- Work on the index (upgrades, the compactor, rebuilds) is now paced when `/config` is mapped through `/mnt/user`, Unraid's default. The share layer does the disk reads and writes there, so 0.47.0 saw none of them.

### Added

- Index work waits while the whole server is struggling (programs stalled on the disks or on memory, from the kernel's pressure figures), and logs when it waits and when it goes on.
