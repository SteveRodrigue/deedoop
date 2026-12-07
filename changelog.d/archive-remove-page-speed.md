---
bump: patch
---
"Remove them…" on the Archives tab opens at once, even on a big array.

### Fixed

- The archive removal page worked out every file inside every archive again
  before listing the few already on your disks, which on two million files
  could take minutes and kept the page from loading. It now lists the archives
  the Archives tab already shows from the counts saved after each scan; every
  file inside is still checked on disk just before each archive is removed.
