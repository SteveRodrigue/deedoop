---
bump: minor
---
The Dashboard, Duplicates and Checks totals no longer recount in the background: each job saves them as it ends.

### Changed

- The totals on the Dashboard, Setup's disk counts, the Duplicates tabs and Checks are saved at the end of each scan, change, undo or regroup, while the index is still in memory, and the pages only show them with a quiet "As of Scan #15, …" line. Clicks, dismissed notices and restarts no longer set off a recount, and nothing counts while a scan runs.
- The "The numbers on this page are from… Newer ones are being worked out" line is gone from those pages.

### Added

- **Recount totals** in Setup works the totals out again as a job, for when they look wrong.

### Fixed

- On a big index on an array disk, the pages spent 19 to 29 minutes recounting after every click and every restart, keeping the disk busy and never looking finished.
