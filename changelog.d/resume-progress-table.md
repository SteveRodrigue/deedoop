---
bump: patch
---
A resumed scan now keeps its completed stages, walk totals, and cumulative running time in the Scan progress table.

### Fixed

- Resuming an interrupted scan after a restart no longer resets `Status` from scratch: completed stages' timings (`disk_times`, `phase_times`, `step_times`), cumulative working time (`active`), and walk counts/sizes for disks that already finished walking are restored from the job's saved progress. Stages finished before the restart now keep their `✓` timing instead of showing `—`, and `Files walked` / `New / changed` / disk sizes stay populated.
