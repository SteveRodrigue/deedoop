---
bump: minor
---
Servers without a cache pool or SSD can keep the index in RAM, with a copy saved to appdata, so pages answer at once even during a scan.

### Added

- `DEEDOOP_INDEX_RAM` (for example `/tmp/deedoop-index`, under the template's advanced settings) keeps the index in that RAM folder. A copy is saved to `/config/deedoop.db` after every job, hourly while a job runs (`DEEDOOP_INDEX_SAVE_MINUTES`), hourly when idle if anything changed, and when the container stops. Each save writes a temporary file in one pass and then replaces the old copy, so a power cut during a save keeps the previous one. At a start the newer of the two copies is used. The Dashboard shows when the index was last saved. On a 2-million-file index every page answered in under 0.1 s from RAM, where the same pages took seconds to minutes from an array disk. The account, sessions and settings stay in appdata.
- The template and the compose example give the container 2 minutes to stop (`--stop-timeout 120`), time for that last save.
