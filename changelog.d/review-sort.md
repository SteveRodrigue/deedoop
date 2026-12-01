---
bump: minor
---
The Review queues can be sorted by size, name, folder or date as well as by closeness, and remember the order you pick.

### Added

- **Order** menu on Review's photo and song/video queues: closest match first (the default), largest or smallest first, name or folder A to Z, newest or oldest first. The choice is saved per queue, and the keyboard keys (K, J, R, B, N, S) follow it.

### Changed

- Similar and re-encoded pairs carry their sort keys and an index per order, so the next pair still comes at once on a big index. Updating fills them in once (a few seconds per 100,000 pairs).
