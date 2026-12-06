---
bump: patch
---
The Changes screen no longer says "Working out the numbers for this page for the first time" before a removal.

### Fixed

- Checking which marked copies a removal would skip read every file in the index, whatever the number of marks (about 3 minutes from a cold array disk for 53 marks), in the background behind a "Working out the numbers" line. It now starts from the marks and takes under a second, so the Changes screen shows the result at once. With more than 5,000 marks, the removal checks the folders as it goes and lists what it skipped.
- Starting a removal read every file in the index for the same reason.
