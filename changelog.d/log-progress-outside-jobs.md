---
bump: minor
---
Work that runs outside a scan or change (upgrading the database, compacting the index) now says it is still at work, and the Log page shows it.

### Added

- "Still working" lines for upgrading the database at start-up, folding a large write-ahead log and compacting the index: after 2, 5, 10 and 15 minutes, then every 15, in the container log.
- A "deedoop itself" entry on the Log page: the latest 500 lines of what ran outside any job since deedoop started, such as the database upgrade, compaction, or a job's process that stopped. Sign-in messages and setup codes never appear there.

### Changed

- Log lines that span several lines, such as a stalled job's stack, keep their line breaks on the Log page.
