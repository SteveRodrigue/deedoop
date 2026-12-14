---
bump: patch
---
The end of a scan, "Building duplicate groups", reads the index in order instead of one disk seek per file, and the job log keeps being saved while it runs.

### Fixed

- "Building duplicate groups › exact copies" (and then "› photos") could run one database query for 45 minutes or more on a large index on an array disk: it fetched each file one disk seek at a time, in hash order, twice. It now reads only the files that share a hash, once, in order: about 10 times fewer seeks on a 2M-file test index, with the same groups.
- When the index was busy for longer than a minute, "progress persist failed: database is locked" stopped saving the running job's progress and log lines until it ended. A busy index now only delays them to the next save.
