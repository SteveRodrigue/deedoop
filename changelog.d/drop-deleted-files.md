---
bump: minor
---
Files deleted from your server now leave the index for good, and the index gets smaller by itself while nothing is running.

### Added

- The index is compacted by itself after 10 quiet minutes (no scan or other job, no form sent): once in full, then a little at a time. A scan, any other job or a saved form stops it at once, and pages keep working. The container log says when it starts and how much it gave back, or why it was skipped (not enough free space next to the index).

### Changed

- Song and video fingerprints have a table of their own: they were also copied into an index that no query used, about 80% of a music library's index. Upgrading moves them once (the waiting page shows meanwhile); the space comes back with the first compaction.

### Fixed

- A rescan dropped nothing: files that were no longer on disk stayed in the index as "gone", with all their hashes, details and fingerprints. Now every file a complete walk did not find is dropped with everything known about it (thumbnails and review decisions no file needs follow), and the scan log says how many on each disk. A share folder deleted from a mounted disk is dropped too. A missing, unmounted or failed disk, a folder that could not be read, a stopped walk and an empty custom folder keep their files, and so does a removal that Undo can still bring back.
- Every changed, gone or deleted file made SQLite read the whole files table to look for archive members (seconds each on a big index on the array); it now uses the members' own index.
