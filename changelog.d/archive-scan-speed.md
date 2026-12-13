---
bump: patch
---
Gentle scans no longer stop a disk for things that are not another app, so archives (Google Takeout) and big files read much faster, and the scan log says where each disk's time goes.

### Fixed

- A gentle scan stepped aside on a disk (15 seconds each time) when it saw deedoop's own reads a second late, the reads Unraid makes to update parity when anything writes to that disk, or deedoop's own pages reading the index. None of these is another app any more; a film playing from the disk still pauses deedoop as before. On a test disk, a 1.5 GB file took 60 seconds to read before and 11 seconds now.
- A disk kept busy by other apps no longer pushes deedoop's allowed speed down to 1 MB/s while deedoop is hashing rather than reading; it slows down only when its own reads add to the load.

### Added

- Every 10 minutes the scan log says, for each disk, how much it read, how long it waited for other apps, how long for the busy target (with how busy the disk was), and how long it worked.
