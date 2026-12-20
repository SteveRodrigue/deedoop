---
bump: minor
---
The scan card shows a table of stages, one row per disk, instead of a bar of 13 segments.

### Added

- **Stages** on the scan card: one row per disk, one column per stage (Walk, Photos, Archives, Quick hash, …, Group). Each cell shows how long the disk took, a bar while it works on it, or that it had nothing to read. Point at a stage's name, or tap it on a phone, to see what it does and where Setup turns it on or off.
- [Scan stages and slots](docs/scan-stages.md): how to read the table, why disks are at different stages, and how disks share the slots, with a simulated run of the real job queue (`scripts/slot_timeline.py` draws it).

### Changed

- The line at the top of the scan card and the job bar say which disks work on which stage (**1 of 4 disks working · disk2 in Quick hash**) instead of **Phases 5 to 12 of 13**.
- The table of disks under the stages lists only the disks at work, under **Working now**.

### Removed

- The 13-segment bar for the whole scan, and the summed progress line under it while disks work on their own stages.
