---
bump: minor
---
A much smaller index: on a 2M-file library with big Takeouts, about 5 GB less (12.7 GB to roughly 8 GB). The first start after this update rebuilds the similar-photo pairs once, which can take an hour or two on an array disk; the waiting page shows how far it is, and a restart carries on where it stopped.

### Changed

- Similar-photo pairs with a file inside an archive (they only feed the archive coverage) no longer carry Review's sort keys, and Review's sort orders index only the pairs it shows. These keys were 7.3 GB of a 12.7 GB index.
- Files inside archives keep only their full hash. Their quick hash was never read.
- The space the old pairs took is given back to the disk a little at a time while nothing runs.
