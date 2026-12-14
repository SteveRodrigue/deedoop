---
bump: patch
---
"Finding similar photos" no longer runs out of memory on a large photo library: it compares and saves in steps of a fixed size.

### Fixed

- "Finding similar photos › comparing" could use several GB of memory on a large library and get the scan killed (exit code -9, about 1.3 million photos on a 12 GB server). One comparison round held arrays as long as every photo times its bucket, and every photo and pair was then held at once as Python objects. The search now works in fixed steps, holds at most about a million pairs, and writes each range of photos' pairs before the next, writing only the pairs that came, went or changed. On a synthetic 1.3-million-photo index the peak fell from 2.3 GB to about 300-400 MB (6.2 GB to under 200 MB for the search alone on more clustered photos), with the same pairs and groups and a little faster.
- Building the similar-photo groups reads the pairs one at a time instead of holding them all.
