---
bump: patch
---
The database upgrade after an update is much faster on a big index, shows its progress, and picks up where it stopped after a restart.

### Changed

- The "getting its database ready" page shows the upgrade step (step x of y), a progress bar with the time left for the big steps, and the deedoop version and build at the bottom.
- The database upgrade uses a bigger page cache.

### Fixed

- Upgrading to database version 17 moved every song and video fingerprint in one transaction: on an index on an array disk it took hours, the write-ahead log grew by gigabytes, and a restart started it over. It now moves them in small batches in file order, after dropping the hash index it was rewriting entry by entry (rebuilt at the end over the much smaller rest), and a restart carries on after the last batch.
- Version 16's Review sort keys are filled in batches too, and a restart in the middle no longer fails on columns already added.
- Before moving the fingerprints, deedoop checks the free space next to the index and warns on the page and in the log when it looks short.
