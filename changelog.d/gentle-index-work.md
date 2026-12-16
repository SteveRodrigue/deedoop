---
bump: minor
---
deedoop is now gentle on your server in everything it does, not only in scans. The 0.46.0 upgrade read and wrote the index at full speed for an hour, and with the index on an array disk the whole server could stop answering. Update (Force Update), then start deedoop again: the upgrade carries on where it stopped, now at a pace the server can live with.

### Changed

- Every heavy task on the index (database upgrades, giving space back, group and pair rebuilds, saved totals) now keeps the index's disk near the busy target from Setup and steps aside while another program reads it, like gentle scans do. It holds even at full scan speed, and even in the middle of one long step.
- Upgrades run at the lowest CPU and disk priority.
- The similar-photo pairs upgrade frees the old table one index at a time instead of all 7 GB in one step.
- An index made before space could be given back a little at a time is no longer rewritten whole to convert it (that step could not be paced). New indexes give space back a little at a time from the start.

### Fixed

- The 0.46.0 upgrade could make an Unraid server with the index on the array stop answering.
