---
bump: patch
---
The Setup page opens at once again on a big index.

### Fixed

- Setup was slow to respond on a big index (about 1.9 million files on an array disk): every load counted the Google Takeout downloads found, and SQLite did it by reading every file in the index. The count is now saved at the end of each scan with the other Setup numbers, and starts from the archives, so the page only reads it. After updating, the "found N Takeout downloads" line comes back after the next scan, or at once with "Recount totals".
