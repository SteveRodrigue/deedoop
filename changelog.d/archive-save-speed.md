---
bump: patch
---
Opening archives no longer sits at "100%, about 0 s left" for minutes per archive, and no longer locks other disks out of the index while it saves.

### Fixed

- Saving an archive's contents read the whole files table first (once per archive, while holding the index's write lock). On a 2.6M-file index on the array that took over 10 minutes per archive, kept the disk at 100% and made other disks fail with "database is locked". It now uses the archive-members index, and so do the archive coverage, the archive page and archive removals.
- Progress for a running phase rounds down and stops at 99.9%, and the time left says "finishing" when everything is counted but the phase is still at work, never "about 0 s left".
- A disk shows "saving to the index" while an archive it has read goes into the index.
