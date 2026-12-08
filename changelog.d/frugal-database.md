---
bump: minor
---
deedoop reads and writes its index far less: a rescan that finds nothing new writes nothing and skips the regrouping, and changes, Review and Setup rebuild only what they touched.

### Changed

- A scan no longer rewrites a row for every file it walks (about 2 million on a big array). Only new, changed, moved and deleted files are written, and a deleted folder is dropped in one step.
- A scan with the same settings as the last one looks only at the files that changed since. When nothing changed, it skips the hash searches, the regrouping and the page totals, and keeps the last results.
- After a scan, only the duplicate groups of the files that changed are rebuilt. Similar-photo and re-encoded pairs are saved by difference instead of being rewritten in full.
- A removal, move or Undo rebuilds only the similar-photo and song/video groups of the files it touched, and moves the page totals by the difference instead of counting everything again.
- Changing the match closeness in Review hands the work to a background job, which rebuilds only the similar groups, the archives' coverage and the Review counts. The page answers at once.
- Turning a match method off in Setup drops only what that method found. Turning one on queues nothing: the next scan looks at every file.
- The status bar, job bar and job log are polled less often and stop while the tab is hidden. The job log is read again only when it has new lines.
- The Organize preview is built again only after a scan or change finishes, not after every saved form or every few minutes during a scan.
- A running job saves its progress once a minute when the index is on an array disk, and only when it changed. The write-ahead log is cut back only when it is over its limit.
- With nothing to run, the worker checks the queue and schedule every minute instead of every 15 seconds. The Changes page's folder checks are kept for 10 minutes, and the appdata size is worked out every 10 minutes.
- Free space inside the index is given back only when it is over a quarter of the file. An interrupted full compaction is tried again at most once a week.

### Removed

- The tip to keep thumbnails in `/tmp`, which is RAM on Unraid.
