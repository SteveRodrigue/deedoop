---
bump: patch
---
Browse's music view, artist pages and date, camera, GPS and no-date filters answer in seconds on a big index read from an array disk.

### Fixed

- Browse: the music view of a share no longer counts every song on each visit. The artists are saved by jobs (scan, change, undo, Recount totals), and a change or Undo adjusts them by what it touched. Measured cold on a simulated array disk with 460,000 songs: 402 s → 2 s.
- Browse: one artist's songs come from a new index (195 s → 9–21 s cold). A year or camera filter reads the photos in date order from an index and stops when the page is full (84 s → 8 s). "No GPS" and "No date" test an index before reading each file (350 s → 31 s).
