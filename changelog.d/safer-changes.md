---
bump: patch
---
Changes survive crashes better, and a change no longer slows the whole index down.

### Changed

- An archive at 100% exact or similar can be removed only once you have kept the photo on disk over each similar photo inside it in Review. Until then the removal screen says which photo still needs a look.

### Fixed

- A change whose process died (out of memory, say) no longer stays "running" for ever: it is marked failed, with Undo for whatever it had already done.
- A power cut or crash between moving a file and writing it down no longer leaves the file stranded in the quarantine. Every file is written down as "in progress" before it is touched, and the next run, Undo or purge looks on disk and records what really happened.
- After a change or an Undo, deedoop rebuilds only the duplicate groups and archive percentages the changed files belong to, instead of all of them.
- Working out archive percentages no longer holds the index's write lock while it reads, so pages and scans don't wait for it.
