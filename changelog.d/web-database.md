---
bump: patch
---
Forms no longer fail with "database is locked" while a scan writes: the account, sessions, security log and settings have a small database of their own.

### Changed

- The admin account, sign-in sessions and throttling, the security log and the settings move from the index (`deedoop.db`) to `deedoop-web.db` next to it in `/config`, once, at the first start. Every form first writes the security log; on an array disk a scan's batch could hold the index's write lock for over a minute, and the form then failed with "database is locked". Writes to the new file never wait for the index, and jobs only read the settings from it.
