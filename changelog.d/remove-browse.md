---
bump: minor
---
The Browse tab is gone: Unraid's own file manager lists your folders. deedoop keeps what only its index can do.

### Removed

- Browse: the folder view, grid, search, music view (artists and albums) and its filter lists. Old Browse links open Organize.
- The work each scan did for Browse at its end: saving the year, camera, artist and codec lists, and counting every song's artist. Together that was up to about 6 minutes on a 2M-file index on an array disk. The artist index added in 0.42.1 is dropped.

### Changed

- Organize has its own filters: name contains, kind, year taken, camera, no date, no GPS and duplicates only. Before, they came from Browse.
