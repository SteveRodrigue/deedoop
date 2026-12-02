---
bump: patch
---
Undo failures keep their files, "Mark all" can't hit the wrong group, and large chunked requests are turned away.

### Fixed

- A file that Undo could not put back (say, a new file now sits at its old path) is no longer deleted when the quarantine is emptied automatically after 30 days. The change shows "undo failed" on the Changes screen, and the file stays until you undo again or empty the quarantine yourself.
- "Mark all for removal" on a Duplicates page loaded before the groups were rebuilt (for example after a Review decision) could mark the copies of another group. It now checks that the group still holds the copies the page showed, and marks nothing if it doesn't.
- A change stopped by a container restart and then dismissed on the Dashboard can still be undone, including the file it was moving when it stopped.

### Security

- The 1 MB limit on request bodies now also applies to bodies sent in chunks without a length, so a large sign-in request can't fill the memory.
