---
bump: patch
---
A locked button now says which job it is waiting for, with a link to that job's log.

### Changed

- "Wait for the current job to finish" on the Remove buttons (Changes, Remove archives) now reads "Wait for Scan #32 to finish", with the job linked to its log. The benchmark notes on the Dashboard and Setup, the Recount totals note and the benchmark's error message name the job the same way, and the sign-in page says which job a queued scan waits for.

### Fixed

- The Dashboard's benchmark note said "during a scan" even when another kind of job was running.
