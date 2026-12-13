---
bump: patch
---
A long, quiet step of a scan now says it is still working every 5 minutes, and full hashing finds its files much faster in a rescan.

### Fixed

- The job log went silent for up to 15 minutes while a step stayed quiet (after the "15 min so far" line, the next one came at 30 minutes), so a scan looked frozen. A quiet step is now mentioned after 2 and 5 minutes and then every 5 minutes for as long as it stays quiet (every minute in Detailed, every 15 in Quiet).
- "Full hashing likely duplicates" could sit 20 minutes or more in "finding files to read" on a large index on an array disk, even when no file was new: the search fetched every file of the index one disk seek at a time. It now reads only the files that share a quick hash with a file still to hash, in order, and holds less in memory.
