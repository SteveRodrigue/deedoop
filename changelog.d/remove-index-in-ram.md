---
bump: patch
---
Index in RAM is removed: on a 12 GB Unraid server it used most of the memory at startup and brought the server down.

### Removed

- The `DEEDOOP_INDEX_RAM` setting ("Index in RAM") and `--stop-timeout 120` in the Unraid template. The index is read from appdata again. A container that still sets the variable ignores it.
- The idle "defragment" that rewrote the whole index to put its pages back in order. It was a full rewrite of the index on the array disk, done only to make reads faster. Giving free space back a little at a time is unchanged.

### Fixed

- A file `deedoop.db.saving` left by a save from RAM that was cut short is removed at start. The index itself was never replaced by a half-written copy.
