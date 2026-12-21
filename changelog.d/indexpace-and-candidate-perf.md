---
bump: patch
---
Scans with the index on an array disk no longer stall for hours stepping aside from their own index reads or probing other disks' hashes.

### Fixed

- Behind `/mnt/user` (`shfs`), `indexpace` no longer triggers 15-second step-aside pauses from its own random SQLite reads: kernel readahead on the array disk (e.g. 128 KB+ per 4 KB page) and unpaced web-UI reads were invisible to `rchar`, causing index reads to wait 4–5 minutes out of every 5. The busy-target governor and host-strain guard remain active.
- Normal paced connections keep SQLite temporary B-trees in memory (`PRAGMA temp_store=MEMORY`) instead of writing to `/tmp` (tmpfs on Unraid) through syscalls that `indexpace` billed at 2× write weight against the array disk's budget. Huge upgrade index builds (`_lean_pairs`) still spill to disk in the index's folder.
- Per-disk candidate queries (`Photos`, `Photo prints`, `Metadata`, `Archives`, `Takeout JSON`, `Media info`, `Video/Song prints`) now filter by `f.root_id` before running correlated `NOT EXISTS` lookups against `hashes`, `media`, `archives`, `sidecar_json`, `av`, and `fingerprints`, so each disk skips other disks' files instead of probing their hashes.
