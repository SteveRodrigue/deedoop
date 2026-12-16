---
bump: patch
---
The database upgrade no longer makes the whole server stop answering when deedoop's appdata goes through /mnt/user.

### Fixed

- Work on the index (upgrades, the compactor, rebuilds) is now paced when `/config` is mapped through `/mnt/user`, Unraid's default. The share layer does the disk reads and writes there, so 0.47.0 saw none of them and ran the upgrade at full speed.

### Added

- Index work waits while the whole server is struggling (programs stalled on the disks or on memory, from the kernel's pressure figures), and logs when it waits and when it goes on. Steps SQLite cannot pause start only once the server is calm.
