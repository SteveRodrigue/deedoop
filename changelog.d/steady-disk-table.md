---
bump: patch
---
The per-disk progress table no longer jumps around while a scan runs.

### Fixed

- The Disk, State, Files walked, New / changed, Progress and Current columns keep their widths during a scan: numbers line up in fixed-width figures, and a long Current file is cut with "…" (its end stays in view). Point at it to see the whole path. On a phone the three columns shown keep their widths too.
