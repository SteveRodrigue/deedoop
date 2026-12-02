---
bump: patch
---
Less work and less memory for scans, changes and Review, and archive percentages that count every file of a non-Takeout archive.

### Fixed

- In an archive that isn't a Google Takeout, small JSON files are now counted like every other file, so a project zip whose only file found nowhere else is `settings.json` no longer shows as 100% exact. Inside a Takeout, Google's JSON files are still not counted.
- Hardlinking a duplicate no longer makes the next scan read its photo details, fingerprint or archive contents again: the bytes are the same, so what the index knew is kept. The same goes for Undo and copies checked across disks.
- A Review decision, or its Undo, rebuilds only the similar-photo groups it changes, not all of them, so clicks stay quick on a large library.
- The Changes page no longer looks at the folder of every marked copy while it loads. That check, which can spin up every disk, runs in the background, and the page says "Checking…" until it is done.
- A share with folders deedoop can't open no longer makes every scan go through all the share's files once per such folder.
- Dropping the contents of archives that are gone now happens in small steps, so pages don't wait for the end of a scan.
- Reading archives uses less memory: an archive inside an archive is opened from memory only up to 256 MB (was 512 MB), and a file kept in memory to be read is held once instead of twice. Pictures over 250 million pixels are refused instead of being decoded up to 500 million.
