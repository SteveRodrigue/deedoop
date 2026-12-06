---
bump: minor
---
A running scan or change no longer goes quiet in its log: it says how far it is every few minutes, and when a step is quiet it says why.

### Added

- Progress lines in the job log: after a minute and then every 5 minutes, each disk (or the job's current step) says how far it is, how fast, the time left and the current file.
- "Still working" lines when nothing has moved for 2 minutes (then 5, 10, 15 and every 15 minutes), saying why when deedoop knows: one big file, a database query still running, a wait for the index write lock, a disk left to another program, or the search for the files to read.
- Each step of "Building duplicate groups", after a scan, a Change, an Undo or a regroup, gets a line with how long it took, and a step that runs three times as long as the last time gets a warning.
- After 30 minutes without progress the log warns, and the container log gets every thread's stack, for a bug report.
- Setup › Job log: Quiet, Normal (default) or Detailed.
- The Log page can hide progress lines, and shows a long job's first 500 lines and its latest instead of only the first ones.

### Changed

- Every line of the job log also goes to the container log (`docker logs`, the Unraid log icon), prefixed with the job's number.
- A phase's last line on a disk says how long it waited for other programs to leave the disk, when that was a minute or more.
