---
bump: patch
---
Reliability, performance, and security hardening across scans, Review counts, plan exports, and the web interface.

### Fixed

- Saved Review photo counts now stay accurate after changes and Undo, matching fresh counts.
- Hardlink previews no longer reject marks that have no kept copy with a misleading folder error.
- Plan CSV exports now stream row-by-row instead of buffering the entire export in memory.
- The Log page's "deedoop itself" view now includes index pacing and restart messages, and Review keyboard shortcuts ignore quote and backslash keys cleanly.

### Changed

- Updated the read-only notice on Remove archives, scanner descriptions, and compaction documentation to match current screens and behavior.
- Capped the Unraid template's `/tmp` tmpfs mount to 256 MB, and deferred dummy password hashing until first sign-in check.

### Security

- Normalized `DEEDOOP_THUMBS` before checking whether it points inside `/mnt` so `..` segments cannot bypass the check.
- Switched media stream hashing and fingerprinting file checks from `os.stat` to `os.lstat` so symlinks are never followed.
- Replaced the remaining integer SQL interpolation in plan rechecking with a bound `?` placeholder.
