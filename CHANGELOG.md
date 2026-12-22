# Changelog

All notable changes to deedoop are listed here, newest first. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow
[Semantic Versioning](https://semver.org/) (before 1.0, a minor version is a new
feature set and a patch version is a fix or a small improvement).

The version is the one in `pyproject.toml` and in the footer of every page.
Pull requests don't edit this file: each adds a fragment in
[changelog.d/](changelog.d/README.md), and the entry and version are written
here when it is merged.
What is planned next is in [ROADMAP.md](ROADMAP.md).

## [0.51.2] - 2026-12-22

A resumed scan now keeps its completed stages, walk totals, and cumulative running time in the Scan progress table. ([#160](https://github.com/SteveRodrigue/deedoop/pull/160))

### Fixed

- Resuming an interrupted scan after a restart no longer resets `Status` from scratch: completed stages' timings (`disk_times`, `phase_times`, `step_times`), cumulative working time (`active`), and walk counts/sizes for disks that already finished walking are restored from the job's saved progress. Stages finished before the restart now keep their `✓` timing instead of showing `—`, and `Files walked` / `New / changed` / disk sizes stay populated.

## [0.51.1] - 2026-12-21

A change that a restart stopped no longer sits "queued" forever with nothing running. ([#158](https://github.com/SteveRodrigue/deedoop/pull/158))

Scans with the index on an array disk no longer stall for hours stepping aside from their own index reads or probing other disks' hashes. ([#159](https://github.com/SteveRodrigue/deedoop/pull/159))

### Fixed

- A change could stay "queued" for good with nothing running and no way to
  start, undo or empty it. A restart had stopped its job before the change
  touched its first file, and Dismiss on the Dashboard closed only the job.
  Dismiss now closes the change too, and deedoop closes any change whose job
  has ended when it starts and after each job, so a stuck one from before
  this fix shows as stopped after the update.
- A change waiting for Resume after a restart now reads "interrupted" on the
  Changes pages, with a link to Resume or Dismiss it on the Dashboard, instead
  of "queued".
- Behind `/mnt/user` (`shfs`), `indexpace` no longer triggers 15-second step-aside pauses from its own random SQLite reads: kernel readahead on the array disk (e.g. 128 KB+ per 4 KB page) and unpaced web-UI reads were invisible to `rchar`, causing index reads to wait 4–5 minutes out of every 5. The busy-target governor and host-strain guard remain active.
- Normal paced connections keep SQLite temporary B-trees in memory (`PRAGMA temp_store=MEMORY`) instead of writing to `/tmp` (tmpfs on Unraid) through syscalls that `indexpace` billed at 2× write weight against the array disk's budget. Huge upgrade index builds (`_lean_pairs`) still spill to disk in the index's folder.
- Per-disk candidate queries (`Photos`, `Photo prints`, `Metadata`, `Archives`, `Takeout JSON`, `Media info`, `Video/Song prints`) now filter by `f.root_id` before running correlated `NOT EXISTS` lookups against `hashes`, `media`, `archives`, `sidecar_json`, `av`, and `fingerprints`, so each disk skips other disks' files instead of probing their hashes.

## [0.51.0] - 2026-12-20

A big file on disk that is also inside an archive is found again: the Archives screen no longer calls it "not on disk yet". ([#156](https://github.com/SteveRodrigue/deedoop/pull/156))

Zips are read faster: a file inside whose size nothing else has is listed, not unzipped, until a file of that size turns up. ([#157](https://github.com/SteveRodrigue/deedoop/pull/157))

### Changed

- A file inside a zip whose size no other file has (on disk, in another archive, or in the same zip) is listed from the zip's table of contents and counted as not on disk yet. It is not unzipped or hashed. When a file of that size turns up, the full-hash step reads just that file from the zip. Photos, JSON files and archives inside archives are always read. This saves the unzip and one hash row per such file. Tar and 7z files are still read whole.

### Fixed

- A file over 128 KB that is on disk and inside an archive, with no other copy on disk, never had its full hash taken (since files inside archives stopped keeping a quick hash), so videos, documents and other big files inside Takeouts and zips showed as not on disk, and their archive never reached 100%. The full-hash step now also reads such files. The next scan checks each disk's big files once for this (reading only the ones that match a file inside an archive by size); later scans look only from new files and new archives.

## [0.50.0] - 2026-12-20

Duplicati backups are read in minutes instead of days, and still checked for duplicate files: deedoop reads each backup's own catalog instead of every 100 KB block. ([#155](https://github.com/SteveRodrigue/deedoop/pull/155))

### Added

- Archives screen: a **Backup sets** card for Duplicati backups. For each set it shows its versions and size, how much it shares with your other backup sets (or that it is a copy of another backup folder), files kept twice in it, files another backup also keeps, and files already on disk ("probably": same name, size and date; "surely": same SHA-256).
- A file deedoop reads in full anyway also gets a SHA-256 when a backup catalog lists a file of its size, so it can be matched with the backup surely.

### Changed

- Duplicati `dblock` volumes are read through their table of contents only (one seek and about 50 KB each), and `dlist` files once each, streamed with a fixed buffer. No row is written per block. The block rows an earlier version wrote for these volumes are removed as each volume is read again.
- Every archive (zip, tar, 7z) is now paced by the bytes read from the disk, not by the bytes it decompresses to, so compressed archives no longer wait for reads that never happen.

## [0.49.0] - 2026-12-20

The scan card shows a table of stages, one row per disk, instead of a bar of 13 segments. ([#154](https://github.com/SteveRodrigue/deedoop/pull/154))

### Added

- **Stages** on the scan card: one row per disk, one column per stage (Walk, Photos, Archives, Quick hash, …, Group). Each cell shows how long the disk took, a bar while it works on it, or that it had nothing to read. Point at a stage's name, or tap it on a phone, to see what it does and where Setup turns it on or off.
- [Scan stages and slots](docs/scan-stages.md): how to read the table, why disks are at different stages, and how disks share the slots, with a simulated run of the real job queue (`scripts/slot_timeline.py` draws it).

### Changed

- The line at the top of the scan card and the job bar say which disks work on which stage (**1 of 4 disks working · disk2 in Quick hash**) instead of **Phases 5 to 12 of 13**.
- The table of disks under the stages lists only the disks at work, under **Working now**.

### Removed

- The 13-segment bar for the whole scan, and the summed progress line under it while disks work on their own stages.

## [0.48.1] - 2026-12-20

Reliability, performance, and security hardening across scans, Review counts, plan exports, and the web interface. ([#152](https://github.com/SteveRodrigue/deedoop/pull/152))

### Changed

- Updated the read-only notice on Remove archives, scanner descriptions, and compaction documentation to match current screens and behavior.
- Capped the Unraid template's `/tmp` tmpfs mount to 256 MB, and deferred dummy password hashing until first sign-in check.

### Fixed

- Saved Review photo counts now stay accurate after changes and Undo, matching fresh counts.
- Hardlink previews no longer reject marks that have no kept copy with a misleading folder error.
- Plan CSV exports now stream row-by-row instead of buffering the entire export in memory.
- The Log page's "deedoop itself" view now includes index pacing and restart messages, and Review keyboard shortcuts ignore quote and backslash keys cleanly.

### Security

- Normalized `DEEDOOP_THUMBS` before checking whether it points inside `/mnt` so `..` segments cannot bypass the check.
- Switched media stream hashing and fingerprinting file checks from `os.stat` to `os.lstat` so symlinks are never followed.
- Replaced the remaining integer SQL interpolation in plan rechecking with a bound `?` placeholder.

## [0.48.0] - 2026-12-18

Quarantined files are easier to get back: Undo sits on each change in the History list, and you can restore only the files you tick. ([#151](https://github.com/SteveRodrigue/deedoop/pull/151))

### Added

- **Restore selected** on a change's page: tick files (or "All on this page") and only those go back where they were; the rest stay in the quarantine. Up to 200 at a time, one page of the list.
- An **Undo** button and a **Pick files** link on each row of the Changes History, so a change no longer has to be opened to be undone.

### Changed

- When another job is running, starting an Undo or a restore says it is queued and starts when that job finishes (for example "starts when Scan #32 finishes"), and the change's page says it is waiting. Jobs still run one at a time.
- "Undo this change" is now "Undo the whole change".

## [0.47.5] - 2026-12-18

The "exact or similar" archive button opens at once and says what it does. ([#150](https://github.com/SteveRodrigue/deedoop/pull/150))

### Changed

- Archives: the "Review…" button for archives at 100% exact or similar is now "Check and remove…", and the screen
  says that a similar photo counts only once you keep the copy on disk in Review. Each archive links to its similar
  photos.

### Fixed

- Opening that screen (and pressing Remove on it) read every file inside every Takeout part again first, which took
  minutes on an array disk. It now lists them from the saved counts. The removal job checks the similar photos in the
  background, and a Takeout with a similar photo nobody chose stays whole: none of its parts is removed.

## [0.47.4] - 2026-12-17

A locked button now says which job it is waiting for, with a link to that job's log. ([#149](https://github.com/SteveRodrigue/deedoop/pull/149))

### Changed

- "Wait for the current job to finish" on the Remove buttons (Changes, Remove archives) now reads "Wait for Scan #32 to finish", with the job linked to its log. The benchmark notes on the Dashboard and Setup, the Recount totals note and the benchmark's error message name the job the same way, and the sign-in page says which job a queued scan waits for.

### Fixed

- The Dashboard's benchmark note said "during a scan" even when another kind of job was running.

## [0.47.3] - 2026-12-17

Scans no longer crawl for hours while looking through the index or walking a big folder when the index sits behind /mnt/user. ([#147](https://github.com/SteveRodrigue/deedoop/pull/147))

### Fixed

- With the index behind /mnt/user (Unraid's default), Unraid's share layer reads the disk for deedoop, so deedoop's careful index pacing took its own reads for another program's. It stepped aside from itself every few seconds, and steps that read a lot of the index ("Quick hashing same-size files: still looking through the index", walking a share's top folder) took hours. It now counts those reads as its own. It still steps aside for real other programs and keeps to the busy target.
- A disk thread no longer pays twice for the files it reads: once from its disk's pace and again from the index's when it saves the hashes.
- The job log now says when index work is slowed down to stay gentle, and why. A folder being walked is called a folder, not "this file".

## [0.47.2] - 2026-12-16

The "getting its database ready" page now shows what a long upgrade is doing. ([#146](https://github.com/SteveRodrigue/deedoop/pull/146))

### Added

- The page names the part of the step that's running and how long it has been going (for example "Building index 3 of 6"). It also shows how much the upgrade has read and written, how long it has paused to stay gentle on the server, whether it is waiting for the server to calm down, and its last eight log lines. Everything comes from memory: drawing the page reads nothing from the index.

### Fixed

- An upgrade that stopped after copying the similar-photo pairs no longer reads the whole list of files inside archives again (about 8 million rows on a big index) before it goes on.

## [0.47.1] - 2026-12-16

The upgrade that slimmed the similar-photo pairs no longer runs for hours or makes the whole server stop answering. ([#143](https://github.com/SteveRodrigue/deedoop/pull/143))

### Added

- Index work waits while the whole server is struggling (programs stalled on the disks or on memory, from the kernel's pressure figures), and logs when it waits and when it goes on.

### Fixed

- The old similar-photo pairs are set aside instead of dropped. SQLite can only drop a table or an index in one step that reads all of it, and on an array disk through `/mnt/user` that ran for more than 12 hours with nothing able to slow it down. The upgrade picks up where an earlier one stopped and finishes with the new pairs' indexes. The old pairs keep their space in the index for now (about 7 GB).
- Work on the index (upgrades, the compactor, rebuilds) is now paced when `/config` is mapped through `/mnt/user`, Unraid's default. The share layer does the disk reads and writes there, so 0.47.0 saw none of them.

## [0.47.0] - 2026-12-16

deedoop is now gentle on your server in everything it does, not only in scans. The 0.46.0 upgrade read and wrote the index at full speed for an hour, and with the index on an array disk the whole server could stop answering. Update (Force Update), then start deedoop again: the upgrade carries on where it stopped, now at a pace the server can live with. ([#142](https://github.com/SteveRodrigue/deedoop/pull/142))

### Changed

- Every heavy task on the index (database upgrades, giving space back, group and pair rebuilds, saved totals) now keeps the index's disk near the busy target from Setup and steps aside while another program reads it, like gentle scans do. It holds even at full scan speed, and even in the middle of one long step.
- Upgrades run at the lowest CPU and disk priority.
- The similar-photo pairs upgrade frees the old table one index at a time instead of all 7 GB in one step.
- An index made before space could be given back a little at a time is no longer rewritten whole to convert it (that step could not be paced). New indexes give space back a little at a time from the start.

### Fixed

- The 0.46.0 upgrade could make an Unraid server with the index on the array stop answering.

## [0.46.0] - 2026-12-15

A much smaller index: on a 2M-file library with big Takeouts, about 5 GB less (12.7 GB to roughly 8 GB). The first start after this update rebuilds the similar-photo pairs once, which can take an hour or two on an array disk; the waiting page shows how far it is, and a restart carries on where it stopped. ([#141](https://github.com/SteveRodrigue/deedoop/pull/141))

### Changed

- Similar-photo pairs with a file inside an archive (they only feed the archive coverage) no longer carry Review's sort keys, and Review's sort orders index only the pairs it shows. These keys were 7.3 GB of a 12.7 GB index.
- Files inside archives keep only their full hash. Their quick hash was never read.
- The space the old pairs took is given back to the disk a little at a time while nothing runs.

## [0.45.3] - 2026-12-15

"Finding similar photos" saves its pairs with fewer scattered writes, and its progress no longer shows 99.9% "finishing" while it is still saving. ([#140](https://github.com/SteveRodrigue/deedoop/pull/140))

### Fixed

- After comparing the photos, "Finding similar photos" showed "99.9% · 1,263,678 of 1,263,678 files · finishing" for hours and the log said "no progress", while it was still saving the pairs it had found. The count is now in photos and only moves when a range of photos is compared and saved, and a line under it says what it is doing ("comparing photos 1 to 369,266: round 120 of 548", "saving the pairs of photos …: 120,000 of 583,711 pairs").
- Each new pair's Review sort details (size, name, folder, date) are written with the pair instead of in a second pass that rewrote every new pair and four indexes again, scattered over an array disk.
- The job log gets a line for each range of photos that took a minute or more, with how long comparing, waiting for the index and writing to disk took, and a summary at the end, so a slow step shows where its time goes.

## [0.45.2] - 2026-12-14

The end of a scan, "Building duplicate groups", reads the index in order instead of one disk seek per file, and the job log keeps being saved while it runs. ([#137](https://github.com/SteveRodrigue/deedoop/pull/137))

"Finding similar photos" no longer runs out of memory on a large photo library: it compares and saves in steps of a fixed size. ([#138](https://github.com/SteveRodrigue/deedoop/pull/138))

### Fixed

- "Building duplicate groups › exact copies" (and then "› photos") could run one database query for 45 minutes or more on a large index on an array disk: it fetched each file one disk seek at a time, in hash order, twice. It now reads only the files that share a hash, once, in order: about 10 times fewer seeks on a 2M-file test index, with the same groups.
- When the index was busy for longer than a minute, "progress persist failed: database is locked" stopped saving the running job's progress and log lines until it ended. A busy index now only delays them to the next save.
- "Finding similar photos › comparing" could use several GB of memory on a large library and get the scan killed (exit code -9, about 1.3 million photos on a 12 GB server). One comparison round held arrays as long as every photo times its bucket, and every photo and pair was then held at once as Python objects. The search now works in fixed steps, holds at most about a million pairs, and writes each range of photos' pairs before the next, writing only the pairs that came, went or changed. On a synthetic 1.3-million-photo index the peak fell from 2.3 GB to about 300-400 MB (6.2 GB to under 200 MB for the search alone on more clustered photos), with the same pairs and groups and a little faster.
- Building the similar-photo groups reads the pairs one at a time instead of holding them all.

## [0.45.1] - 2026-12-13

A long, quiet step of a scan now says it is still working every 5 minutes, and full hashing finds its files much faster in a rescan. ([#136](https://github.com/SteveRodrigue/deedoop/pull/136))

### Fixed

- The job log went silent for up to 15 minutes while a step stayed quiet (after the "15 min so far" line, the next one came at 30 minutes), so a scan looked frozen. A quiet step is now mentioned after 2 and 5 minutes and then every 5 minutes for as long as it stays quiet (every minute in Detailed, every 15 in Quiet).
- "Full hashing likely duplicates" could sit 20 minutes or more in "finding files to read" on a large index on an array disk, even when no file was new: the search fetched every file of the index one disk seek at a time. It now reads only the files that share a quick hash with a file still to hash, in order, and holds less in memory.

## [0.45.0] - 2026-12-13

The Dashboard now shows how many files sit in the quarantine and how much space they hold. ([#135](https://github.com/SteveRodrigue/deedoop/pull/135))

### Added

- **In quarantine** tile on the Dashboard: the files your changes moved to the quarantine, their size and when they are deleted for good, linked to the Changes history. Each change, Undo and emptying of the quarantine moves it by the files it touched; it never counts your files, and Recount totals in Setup counts it again from the changes' journal.

## [0.44.1] - 2026-12-13

Gentle scans no longer stop a disk for things that are not another app, so archives (Google Takeout) and big files read much faster, and the scan log says where each disk's time goes. ([#134](https://github.com/SteveRodrigue/deedoop/pull/134))

### Added

- Every 10 minutes the scan log says, for each disk, how much it read, how long it waited for other apps, how long for the busy target (with how busy the disk was), and how long it worked.

### Fixed

- A gentle scan stepped aside on a disk (15 seconds each time) when it saw deedoop's own reads a second late, the reads Unraid makes to update parity when anything writes to that disk, or deedoop's own pages reading the index. None of these is another app any more; a film playing from the disk still pauses deedoop as before. On a test disk, a 1.5 GB file took 60 seconds to read before and 11 seconds now.
- A disk kept busy by other apps no longer pushes deedoop's allowed speed down to 1 MB/s while deedoop is hashing rather than reading; it slows down only when its own reads add to the load.

## [0.44.0] - 2026-12-08

deedoop reads and writes its index far less: a rescan that finds nothing new writes nothing and skips the regrouping, and changes, Review and Setup rebuild only what they touched. ([#132](https://github.com/SteveRodrigue/deedoop/pull/132))

Keep, "Images are different" and the other Review choices answer at once on a big library. ([#133](https://github.com/SteveRodrigue/deedoop/pull/133))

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
- The similar groups on the Duplicates tab, and their "to review" counts, catch up with your Review choices at the next scan or change. Marks and removals read your choices directly, as before.

### Removed

- The tip to keep thumbnails in `/tmp`, which is RAM on Unraid.

### Fixed

- A Review choice on similar photos, songs or videos took minutes on a large index: each click rebuilt the similar groups around the pair, and similar photos chain into sets of tens of thousands. A click now saves the choice and the Review counts only (one click: 6 minutes to half a second on a 2-million-file test index on a slow disk).

## [0.43.1] - 2026-12-08

A **Files ↗** link in the menu opens Unraid's own file manager, where the Browse tab used to be. ([#131](https://github.com/SteveRodrigue/deedoop/pull/131))

### Added

- **Files ↗** in the menu opens Unraid's file manager (Shares, `/mnt/user`) in a new tab. It uses the server you opened deedoop on, with http on port 80. If your Unraid web UI uses https or another port, set `DEEDOOP_UNRAID_URL` ("Unraid web UI" in the template's advanced settings).

## [0.43.0] - 2026-12-08

The Browse tab is gone: Unraid's own file manager lists your folders. deedoop keeps what only its index can do. ([#130](https://github.com/SteveRodrigue/deedoop/pull/130))

### Changed

- Organize has its own filters: name contains, kind, year taken, camera, no date, no GPS and duplicates only. Before, they came from Browse.

### Removed

- Browse: the folder view, grid, search, music view (artists and albums) and its filter lists. Old Browse links open Organize.
- The work each scan did for Browse at its end: saving the year, camera, artist and codec lists, and counting every song's artist. Together that was up to about 6 minutes on a 2M-file index on an array disk. The artist index added in 0.42.1 is dropped.

## [0.42.2] - 2026-12-08

Index in RAM is removed: on a 12 GB Unraid server it used most of the memory at startup and brought the server down. ([#129](https://github.com/SteveRodrigue/deedoop/pull/129))

### Removed

- The `DEEDOOP_INDEX_RAM` setting ("Index in RAM") and `--stop-timeout 120` in the Unraid template. The index is read from appdata again. A container that still sets the variable ignores it.
- The idle "defragment" that rewrote the whole index to put its pages back in order. It was a full rewrite of the index on the array disk, done only to make reads faster. Giving free space back a little at a time is unchanged.

### Fixed

- A file `deedoop.db.saving` left by a save from RAM that was cut short is removed at start. The index itself was never replaced by a half-written copy.

## [0.42.1] - 2026-12-08

Browse's music view, artist pages and date, camera, GPS and no-date filters answer in seconds on a big index read from an array disk. ([#128](https://github.com/SteveRodrigue/deedoop/pull/128))

### Fixed

- Browse: the music view of a share no longer counts every song on each visit. The artists are saved by jobs (scan, change, undo, Recount totals), and a change or Undo adjusts them by what it touched. Measured cold on a simulated array disk with 460,000 songs: 402 s → 2 s.
- Browse: one artist's songs come from a new index (195 s → 9–21 s cold). A year or camera filter reads the photos in date order from an index and stops when the page is full (84 s → 8 s). "No GPS" and "No date" test an index before reading each file (350 s → 31 s).

## [0.42.0] - 2026-12-07

Servers without a cache pool or SSD can keep the index in RAM, with a copy saved to appdata, so pages answer at once even during a scan. ([#127](https://github.com/SteveRodrigue/deedoop/pull/127))

### Added

- `DEEDOOP_INDEX_RAM` (for example `/tmp/deedoop-index`, under the template's advanced settings) keeps the index in that RAM folder. A copy is saved to `/config/deedoop.db` after every job, hourly while a job runs (`DEEDOOP_INDEX_SAVE_MINUTES`), hourly when idle if anything changed, and when the container stops. Each save writes a temporary file in one pass and then replaces the old copy, so a power cut during a save keeps the previous one. At a start the newer of the two copies is used. The Dashboard shows when the index was last saved. On a 2-million-file index every page answered in under 0.1 s from RAM, where the same pages took seconds to minutes from an array disk. The account, sessions and settings stay in appdata.
- The template and the compose example give the container 2 minutes to stop (`--stop-timeout 120`), time for that last save.

## [0.41.6] - 2026-12-07

When nothing runs, deedoop puts the index's pages back in order once they have come apart, so pages read the disk in one go instead of seeking for every page. ([#126](https://github.com/SteveRodrigue/deedoop/pull/126))

### Changed

- The quiet-time compaction now also checks how scattered the index is (the share of pages of the big tables that follow each other in the file, from a small sample). Below half, it rewrites the index in order with a full VACUUM, under the same rules as before: only after 10 quiet minutes, at idle disk priority, with enough free space next to the index, and any job or saved form stops it. On a 2M-file index on a slow disk, reading the files per disk went from 86 s to 2.8 s and the photo details from 55 s to 1.8 s.

## [0.41.5] - 2026-12-07

Forms no longer fail with "database is locked" while a scan writes: the account, sessions, security log and settings have a small database of their own. ([#125](https://github.com/SteveRodrigue/deedoop/pull/125))

### Changed

- The admin account, sign-in sessions and throttling, the security log and the settings move from the index (`deedoop.db`) to `deedoop-web.db` next to it in `/config`, once, at the first start. Every form first writes the security log; on an array disk a scan's batch could hold the index's write lock for over a minute, and the form then failed with "database is locked". Writes to the new file never wait for the index, and jobs only read the settings from it.

## [0.41.4] - 2026-12-07

After a change, the archives' coverage is updated from the archive files that share content with what changed, instead of rechecking every file of every such archive. ([#124](https://github.com/SteveRodrigue/deedoop/pull/124))

### Changed

- A change or its Undo reads the status of the archive members that share content with the changed files (the same bytes, the same photo or a similar photo) before and after, and moves each archive's coverage counts by the difference. It used to work out every member of every archive that shares anything with them again: 3 minutes for 25 archives after a change on a 1.9M-file index. An archive that is itself removed or put back is still worked out whole.

## [0.41.3] - 2026-12-07

After a change or an Undo the page totals move by what changed instead of being counted again, and searching or filtering Duplicates, the Changes list and song or video decisions no longer read the whole index. ([#123](https://github.com/SteveRodrigue/deedoop/pull/123))

### Changed

- A change or its Undo no longer counts the Dashboard numbers, files per disk, Duplicates tabs, Checks and Review counts again over the whole index: it reads the files and groups it touched before and after and moves the saved totals by the difference. On a 2M-file index on a slow disk this step went from about 15 minutes to about 11 seconds. Browse's filter lists stay as they are (the copy you keep has the same dates and cameras).
- Duplicates search and the disk filter read the matching files once instead of checking every group one by one: on a 2M-file index on a slow array disk a search went from about 4 minutes to about 30 seconds the first time, under a second after that.
- Duplicates filtered by kind (photos, videos, music...) take their count from the totals saved by the last scan. Other filters count up to 1,000 groups and show "1,000+" and "at least" beyond that, with Next pages still working.
- The Changes list is sorted with a new index on mark size instead of joining every mark to sort it.
- Deciding or undoing a re-encoded song or video pair rebuilds only the groups around that pair, not every song and video group (was 7 minutes cold on a big index).

## [0.41.2] - 2026-12-07

SQLite now knows which tables are small, so pages that join marks or archives with your files no longer read every file first. ([#122](https://github.com/SteveRodrigue/deedoop/pull/122))

### Changed

- At every start deedoop writes fixed planner statistics for its small tables (marks, archives, jobs, sign-in), the same on every install. A count of the marks that read every file of a 2M-file index (3 s warm, minutes on a busy array disk) now reads only the marks (0.01 s). The big tables keep the plans they were tuned for.
- A new test loads every page and runs the main buttons on two synthetic indexes, one four times bigger than the other, and fails when a request's work grows with the index. The requests that still do are listed with the reason and are being fixed next.

## [0.41.1] - 2026-12-07

Browse opens quickly on a big index on an array disk, and its searches and filters read far less of it. ([#121](https://github.com/SteveRodrigue/deedoop/pull/121))

### Fixed

- Browse no longer reads the whole index for its year, camera, artist and codec lists after every restart, every scan and every five minutes of one (over two minutes from a cold array disk, with the page's other reads waiting behind it). Jobs save the lists with the other totals; until the next one does, Browse says the lists fill in then, or with **Recount totals** in Setup.
- A list of photos no longer asks for its 100 thumbnails all at once: they are made two at a time, so opening another folder answers at once instead of waiting behind them, and thumbnails of a page you left are not made.
- A name search from the top of a share counts its matches from the index of names, reading about a fifth of what it read before.
- Year and camera filters find a page's files from the indexes before reading them (about a third of the disk reads), and **Duplicates only** skips files with no copies without reading them (over ten times fewer on a disk with few duplicates).

## [0.41.0] - 2026-12-07

"Remove them…" on the Archives tab opens at once, even on a big array. ([#120](https://github.com/SteveRodrigue/deedoop/pull/120))

Moving duplicates to the quarantine is instant again: big files are no longer read twice before the move. ([#119](https://github.com/SteveRodrigue/deedoop/pull/119))

### Added

- **Paranoid mode** in Setup, Changes (off by default): reads both copies again before a delete, a hardlink or emptying the quarantine, and shows how much has been read.

### Changed

- A file the scan hashed and that has not changed since (size and date) is trusted: moving it to the quarantine is a rename on the same disk and reads nothing (it used to read both copies, about 6 GB per pair of 3 GB videos). Deletes and hardlinks no longer read both copies either, unless paranoid mode is on.
- Before the quarantine is emptied, the kept copy is checked again (still there and unchanged, or moved by Organize). A quarantined file whose kept copy fails that check is kept back with the reason, marked **kept back** on the Changes screen; the change is no longer emptied automatically and **Undo** puts the file back.
- Emptying the quarantine shows its progress on the status bar.

### Fixed

- The archive removal page worked out every file inside every archive again
  before listing the few already on your disks, which on two million files
  could take minutes and kept the page from loading. It now lists the archives
  the Archives tab already shows from the counts saved after each scan; every
  file inside is still checked on disk just before each archive is removed.

## [0.40.2] - 2026-12-06

The Setup page opens at once again on a big index. ([#118](https://github.com/SteveRodrigue/deedoop/pull/118))

### Fixed

- Setup was slow to respond on a big index (about 1.9 million files on an array disk): every load counted the Google Takeout downloads found, and SQLite did it by reading every file in the index. The count is now saved at the end of each scan with the other Setup numbers, and starts from the archives, so the page only reads it. After updating, the "found N Takeout downloads" line comes back after the next scan, or at once with "Recount totals".

## [0.40.1] - 2026-12-06

The Changes screen no longer says "Working out the numbers for this page for the first time" before a removal. ([#117](https://github.com/SteveRodrigue/deedoop/pull/117))

### Fixed

- Checking which marked copies a removal would skip read every file in the index, whatever the number of marks (about 3 minutes from a cold array disk for 53 marks), in the background behind a "Working out the numbers" line. It now starts from the marks and takes under a second, so the Changes screen shows the result at once. With more than 5,000 marks, the removal checks the folders as it goes and lists what it skipped.
- Starting a removal read every file in the index for the same reason.

## [0.40.0] - 2026-12-06

A Takeout or other archive you move or rename is no longer read again at its new place. ([#116](https://github.com/SteveRodrigue/deedoop/pull/116))

### Added

- An archive moved or renamed outside deedoop keeps its contents in the index: the scan finds it at its new place with the same bytes and the scan log says "moved here from …". Same bytes is told from the same file on the same disk, the archive's BLAKE3 (a tar's is now taken while it is read), or a zip's quick hash and signature (its central directory, read from the end of the file). Zips read before this get their signature on the next scan, in seconds each.
- Two disks never read two copies of the same archive at the same time: the second waits for the first, then takes its contents.

### Changed

- An archive no longer on disk stays in the index until the archive step of the scan has run, then is dropped ("archives no longer on disk dropped from the index").

## [0.39.0] - 2026-12-06

Nothing counts in the background any more: Review decisions and marks update their own numbers at once, so no page says "being worked out". ([#115](https://github.com/SteveRodrigue/deedoop/pull/115))

### Changed

- Review's counts, the "copies you chose not to keep in Review" line on the Changes screen and the similar-photo numbers on the Dashboard and Duplicates now follow each decision at once, without counting again. They are saved by the jobs like the other page totals; a new match closeness counts them again as a job.
- The marked total (Duplicates, Changes) is read from the marks alone: each mark keeps its file's size. On a cold array disk it took a minute for 20,000 marks, and with no marks at all SQLite read every file.
- Finding the copies you chose not to keep in Review starts from your decisions instead of every similar pair: about ten minutes on a cold two-million-file index before, seconds now.

### Removed

- The background counting behind the pages, and its "newer ones are being worked out" line. An uncounted number shows "–".

## [0.38.0] - 2026-12-06

The Dashboard, Duplicates and Checks totals no longer recount in the background: each job saves them as it ends. ([#114](https://github.com/SteveRodrigue/deedoop/pull/114))

### Added

- **Recount totals** in Setup works the totals out again as a job, for when they look wrong.

### Changed

- The totals on the Dashboard, Setup's disk counts, the Duplicates tabs and Checks are saved at the end of each scan, change, undo or regroup, while the index is still in memory, and the pages only show them with a quiet "As of Scan #15, …" line. Clicks, dismissed notices and restarts no longer set off a recount, and nothing counts while a scan runs.
- The "The numbers on this page are from… Newer ones are being worked out" line is gone from those pages.

### Fixed

- On a big index on an array disk, the pages spent 19 to 29 minutes recounting after every click and every restart, keeping the disk busy and never looking finished.

## [0.37.0] - 2026-12-06

Work that runs outside a scan or change (upgrading the database, compacting the index) now says it is still at work, and the Log page shows it. ([#113](https://github.com/SteveRodrigue/deedoop/pull/113))

### Added

- "Still working" lines for upgrading the database at start-up, folding a large write-ahead log and compacting the index: after 2, 5, 10 and 15 minutes, then every 15, in the container log.
- A "deedoop itself" entry on the Log page: the latest 500 lines of what ran outside any job since deedoop started, such as the database upgrade, compaction, or a job's process that stopped. Sign-in messages and setup codes never appear there.

### Changed

- Log lines that span several lines, such as a stalled job's stack, keep their line breaks on the Log page.

## [0.36.0] - 2026-12-06

A running scan or change no longer goes quiet in its log: it says how far it is every few minutes, and when a step is quiet it says why. ([#112](https://github.com/SteveRodrigue/deedoop/pull/112))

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

## [0.35.0] - 2026-12-06

Review now also finds other versions of the same song, offline, from the fingerprints deedoop already has. ([#111](https://github.com/SteveRodrigue/deedoop/pull/111))

### Added

- **Other versions of the same song** in Review's **Songs and videos** queue: a radio edit and the album track,
  a remaster, a copy with extra silence or a cut intro, a song cut from a longer file. Lengths no longer have to be
  within 3 seconds and the start may be anywhere in the first two minutes; these pairs carry an **Other version**
  label and say how much longer one copy is. They are found from the stored fingerprints, so no file is read again
  and nothing leaves the server; they appear after the next scan.
- Each Review pair says how much space keeping the suggested copy frees.

## [0.34.0] - 2026-12-06

The image now runs Python 3.14 instead of 3.12. Nothing changes on screen. ([#110](https://github.com/SteveRodrigue/deedoop/pull/110))

Jellyfin, Plex and your other containers stay responsive while deedoop scans: it waits while another app reads a disk, leaves them the CPU and stops pushing their files out of memory. ([#109](https://github.com/SteveRodrigue/deedoop/pull/109))

### Added

- Setup > Disk mode > Sharing the server: **Step aside while another app reads a disk** (on by default with Gentle's busy target). While another program reads a disk deedoop is scanning (Jellyfin playing a film, Plex loading posters), deedoop stops reading that disk until it has been free for 15 seconds; its other disks keep their pace, and Stop and Pause still work. deedoop tells the other program's reads from its own with the kernel's counters, and the scan log says when it steps aside.
- Setup suggests `--cpu-shares=256` when the container still has Docker's default CPU share, which is the same as every other container's whatever deedoop's priority. The Unraid template and the Compose example now set it; a container you already created needs it added to Extra Parameters by hand.

### Changed

- The image is built on Python 3.14. Its standard library reads zstd itself, so
  the `backports-zstd` package is no longer installed.
- Gentle scans run ffmpeg with one decoding thread instead of one per core, so a transcode keeps the cores.
- Every file a scan reads, small photos and archives included, is dropped from the memory cache afterwards, so other containers' cached files (posters, databases) stay in RAM.

## [0.33.0] - 2026-12-06

Each archive's contents are read once: a second copy of the same Takeout is not opened, and a big archive a scan stopped partway through carries on from where it stopped. ([#108](https://github.com/SteveRodrigue/deedoop/pull/108))

Setup's Disk mode and Scan settings cards save on their own, like every other card. ([#107](https://github.com/SteveRodrigue/deedoop/pull/107))

### Added

- Two archive files with the same bytes (same size and BLAKE3 hash, or a hardlink) are read once: the second takes the first one's contents in the index, and the scan log says "the same file as …". The archive hashes this takes are kept, so the exact-copy steps do not read them again.
- A big archive is saved about once a minute while it is read, and when a scan is stopped. The next scan carries on from the file where it stopped ("carrying on from file N" in the scan log): a zip skips straight there, a tar streams past what is already saved without hashing it.

### Changed

- An archive read only partway shows as unreadable on the Archives screen and is never offered for removal until it is read to the end.

### Fixed

- Disk mode and Scan settings each have their own **Save settings** button. Disk mode used to send you to the end of Schedule to save, and Scan settings had to be saved from the Scanners card.

## [0.32.2] - 2026-12-06

A change (removing or moving files) no longer sits for hours in "Building duplicate groups" on a big index. ([#105](https://github.com/SteveRodrigue/deedoop/pull/105))

### Fixed

- After a change, "Building duplicate groups" looked for archives holding the same content by walking every hash in the index once for each batch of 500 changed files (hours on about 2 million files on an array disk), and kept the disk too busy for the page counts to finish. It now looks up only the changed files: seconds instead of hours.
- A review decision in a big group of similar photos no longer reads every similar group to rebuild it.

## [0.32.1] - 2026-12-03

The per-disk progress table no longer jumps around while a scan runs. ([#101](https://github.com/SteveRodrigue/deedoop/pull/101))

### Fixed

- The Disk, State, Files walked, New / changed, Progress and Current columns keep their widths during a scan: numbers line up in fixed-width figures, and a long Current file is cut with "…" (its end stays in view). Point at it to see the whole path. On a phone the three columns shown keep their widths too.

## [0.32.0] - 2026-12-02

Gentle scans now keep each disk about 50% busy instead of reading it at a fixed 40 MB/s, and the benchmark can propose reading every disk at once at that pace. ([#100](https://github.com/SteveRodrigue/deedoop/pull/100))

### Added

- Setup > Disk mode > Sharing the server: Gentle holds each disk back by **how busy it is** (default about 50% busy, the Busy column of the header's monitor) or by **a fixed speed** in MB/s. With the busy target, deedoop reads faster while a disk is quiet and slows down on its own while another container, a parity update or the index keeps that disk busier. Each file opened counts as a seek, so disks full of small photos slow down too.
- The scan log says, per disk, whether it is kept at the busy target or read at the fixed cap (when this container cannot see the drive's busy time).

### Changed

- With the busy target, the benchmark proposes as many disks at once as fit at that pace, within 80% of the most your controller delivered and of what the CPU hashes, instead of 2 at most. Run the benchmark again to get the new proposal; results saved before keep proposing 2.
- ffmpeg's media stream hash and the ExifTool, ffprobe and fingerprint reads now count toward a gentle scan's limit per disk.

## [0.31.0] - 2026-12-02

deedoop now waits while Unraid checks or rebuilds parity, so the two don't slow each other down. ([#99](https://github.com/SteveRodrigue/deedoop/pull/99))

### Added

- While Unraid runs a parity check, parity sync, data rebuild or disk clear, a running scan or change pauses and carries on by itself when it ends; a job started meanwhile waits in the queue. The status bar and the Dashboard say what the job waits for and how far Unraid is, and **Run anyway** lets it share the disks this time. When Unraid pauses its own check (its Pause button or the Parity Check Tuning plugin), deedoop carries on.
- The benchmark only runs during normal Unraid operation: it can't be started while a parity check, sync, rebuild or clear runs (its numbers would include Unraid's reads), and one that is running stops when such an operation starts, with a line in the scan log.
- Setup has an **Unraid parity checks** card to turn the waiting off; it also says whether deedoop can see Unraid's array status.
- The Unraid template mounts **Unraid array status** (`/var/local/emhttp`, read-only), where deedoop reads the four `mdResync…` fields of `var.ini` and nothing else. An existing container needs this path added by hand; see the install guide, Parity checks. Without it deedoop never waits, and the Dashboard and Setup warn that a scan during a parity check can make both very slow and the pages unresponsive, with the steps to add it.

## [0.30.5] - 2026-12-02

Small fixes from the code review: safer moves, a tidier index and scan log, and a quieter security log. ([#98](https://github.com/SteveRodrigue/deedoop/pull/98))

### Fixed

- Pressing Undo on the day the quarantine is emptied automatically now calls the emptying off, so it can't delete the files first. Undo and emptying the quarantine can no longer be queued twice for the same change.
- When a file copied to another disk is checked but its original can't be moved to the quarantine, the copy is removed again instead of staying behind as a duplicate the index doesn't know about.
- On a filesystem without hardlinks, moving a file no longer risks overwriting a file that appeared at the destination at the same moment: it moves only when nothing is there.
- A folder added by hand under "Other folders" that is also a share folder no longer makes every scan fail once the share is ticked: it becomes that share's folder, and nothing is read again.
- A file whose details can't be read during a scan (a disk error, say) is kept in the index with a warning, instead of being dropped and read again in full later.
- In 7z archives, a file name that appears twice no longer loses its name, size and date, and one name the 7z reader refuses no longer stops the whole archive from being read; that file counts as not read.
- The scan log keeps warnings and errors past its first 1,000 lines, so one near the end of a long scan is still there.
- The thumbnail cache keeps the thumbnails people look at, and is checked once a day instead of every hour, so its disk can sleep.
- Marking by rule on the Duplicates page works through the groups a few hundred at a time.

### Security

- A photo thumbnail is made only from the file the scan saw, never through a symbolic link put in its place since (as songs, videos and video stills already were).
- Forms posted from other sites by someone who isn't signed in are still refused every time, but only 20 per address every 10 minutes are written to the security log, so a flood can't push the real sign-in events out.
- Every value in the index's SQL now goes in a `?` placeholder, numbers too.

## [0.30.4] - 2026-12-02

Undo failures keep their files, "Mark all" can't hit the wrong group, and large chunked requests are turned away. ([#97](https://github.com/SteveRodrigue/deedoop/pull/97))

Less work and less memory for scans, changes and Review, and archive percentages that count every file of a non-Takeout archive. ([#97](https://github.com/SteveRodrigue/deedoop/pull/97))

### Fixed

- A file that Undo could not put back (say, a new file now sits at its old path) is no longer deleted when the quarantine is emptied automatically after 30 days. The change shows "undo failed" on the Changes screen, and the file stays until you undo again or empty the quarantine yourself.
- "Mark all for removal" on a Duplicates page loaded before the groups were rebuilt (for example after a Review decision) could mark the copies of another group. It now checks that the group still holds the copies the page showed, and marks nothing if it doesn't.
- A change stopped by a container restart and then dismissed on the Dashboard can still be undone, including the file it was moving when it stopped.
- In an archive that isn't a Google Takeout, small JSON files are now counted like every other file, so a project zip whose only file found nowhere else is `settings.json` no longer shows as 100% exact. Inside a Takeout, Google's JSON files are still not counted.
- Hardlinking a duplicate no longer makes the next scan read its photo details, fingerprint or archive contents again: the bytes are the same, so what the index knew is kept. The same goes for Undo and copies checked across disks.
- A Review decision, or its Undo, rebuilds only the similar-photo groups it changes, not all of them, so clicks stay quick on a large library.
- The Changes page no longer looks at the folder of every marked copy while it loads. That check, which can spin up every disk, runs in the background, and the page says "Checking…" until it is done.
- A share with folders deedoop can't open no longer makes every scan go through all the share's files once per such folder.
- Dropping the contents of archives that are gone now happens in small steps, so pages don't wait for the end of a scan.
- Reading archives uses less memory: an archive inside an archive is opened from memory only up to 256 MB (was 512 MB), and a file kept in memory to be read is held once instead of twice. Pictures over 250 million pixels are refused instead of being decoded up to 500 million.

### Security

- The 1 MB limit on request bodies now also applies to bodies sent in chunks without a length, so a large sign-in request can't fill the memory.

## [0.30.3] - 2026-12-02

The database upgrade after an update is much faster on a big index, shows its progress, and picks up where it stopped after a restart. ([#96](https://github.com/SteveRodrigue/deedoop/pull/96))

Changes survive crashes better, and a change no longer slows the whole index down. ([#95](https://github.com/SteveRodrigue/deedoop/pull/95))

### Changed

- The "getting its database ready" page shows the upgrade step (step x of y), a progress bar with the time left for the big steps, and the deedoop version and build at the bottom.
- The database upgrade uses a bigger page cache.
- An archive at 100% exact or similar can be removed only once you have kept the photo on disk over each similar photo inside it in Review. Until then the removal screen says which photo still needs a look.

### Fixed

- Upgrading to database version 17 moved every song and video fingerprint in one transaction: on an index on an array disk it took hours, the write-ahead log grew by gigabytes, and a restart started it over. It now moves them in small batches in file order, after dropping the hash index it was rewriting entry by entry (rebuilt at the end over the much smaller rest), and a restart carries on after the last batch.
- Version 16's Review sort keys are filled in batches too, and a restart in the middle no longer fails on columns already added.
- Before moving the fingerprints, deedoop checks the free space next to the index and warns on the page and in the log when it looks short.
- A change whose process died (out of memory, say) no longer stays "running" for ever: it is marked failed, with Undo for whatever it had already done.
- A power cut or crash between moving a file and writing it down no longer leaves the file stranded in the quarantine. Every file is written down as "in progress" before it is touched, and the next run, Undo or purge looks on disk and records what really happened.
- After a change or an Undo, deedoop rebuilds only the duplicate groups and archive percentages the changed files belong to, instead of all of them.
- Working out archive percentages no longer holds the index's write lock while it reads, so pages and scans don't wait for it.

## [0.30.2] - 2026-12-02

Two ways to lose every copy of a file are closed: a change waiting in the queue now keeps the copy it counts on, and an archive with files inside that were never compared is no longer shown as fully on disk. ([#94](https://github.com/SteveRodrigue/deedoop/pull/94))

### Fixed

- A removal waiting in the queue (behind a scan, say) did not protect the copy it keeps. A second removal queued after it, with "Mark all for removal" or Review's "Remove both", could remove that copy too, leaving none. Now such copies stay marked, with the reason, until the first change has run, and each removal checks the other waiting changes again just before it touches a file. An archive removal no longer counts on a loose copy that another waiting change will remove (#64).
- An archive holding the same path twice (an appended tar keeps each newer version after the older one) or a name the index cannot hold could show as "100% exact" and be offered for removal, though a file inside was compared with nothing. Such files now count as not on disk, the removal is skipped with the reason, and the Archives tab counts them as new. Zips indexed by an earlier version have their list of files checked just before removal; tar and 7z archives indexed by an earlier version are read once more by the next scan (#65).

## [0.30.1] - 2026-12-02

Opening archives no longer sits at "100%, about 0 s left" for minutes per archive, and no longer locks other disks out of the index while it saves. ([#63](https://github.com/SteveRodrigue/deedoop/pull/63))

### Fixed

- Saving an archive's contents read the whole files table first (once per archive, while holding the index's write lock). On a 2.6M-file index on the array that took over 10 minutes per archive, kept the disk at 100% and made other disks fail with "database is locked". It now uses the archive-members index, and so do the archive coverage, the archive page and archive removals.
- Progress for a running phase rounds down and stops at 99.9%, and the time left says "finishing" when everything is counted but the phase is still at work, never "about 0 s left".
- A disk shows "saving to the index" while an archive it has read goes into the index.

## [0.30.0] - 2026-12-02

Files deleted from your server now leave the index for good, and the index gets smaller by itself while nothing is running. ([#62](https://github.com/SteveRodrigue/deedoop/pull/62))

### Added

- The index is compacted by itself after 10 quiet minutes (no scan or other job, no form sent): once in full, then a little at a time. A scan, any other job or a saved form stops it at once, and pages keep working. The container log says when it starts and how much it gave back, or why it was skipped (not enough free space next to the index).

### Changed

- Song and video fingerprints have a table of their own: they were also copied into an index that no query used, about 80% of a music library's index. Upgrading moves them once (the waiting page shows meanwhile); the space comes back with the first compaction.

### Fixed

- A rescan dropped nothing: files that were no longer on disk stayed in the index as "gone", with all their hashes, details and fingerprints. Now every file a complete walk did not find is dropped with everything known about it (thumbnails and review decisions no file needs follow), and the scan log says how many on each disk. A share folder deleted from a mounted disk is dropped too. A missing, unmounted or failed disk, a folder that could not be read, a stopped walk and an empty custom folder keep their files, and so does a removal that Undo can still bring back.
- Every changed, gone or deleted file made SQLite read the whole files table to look for archive members (seconds each on a big index on the array); it now uses the members' own index.

## [0.29.1] - 2026-12-01

The line that shows while page numbers are refreshed now says, in plain words, how old they are, when the new ones should be ready and that there is nothing to do. ([#61](https://github.com/SteveRodrigue/deedoop/pull/61))

### Changed

- "Updating in the background. Numbers below are from 22:53" is now "The numbers on this page are from 22:53 (8 h ago). Newer ones are being worked out since 23:10 and should be ready around 23:35 (the last count took 25 min). They replace these on their own; nothing to do."
- When a count takes longer than last time, the line says so, and that the scan is keeping the disks busy when one runs; while it waits for another page's count, it says it is next in line.

## [0.29.0] - 2026-12-01

On a phone the header is one short row again: the menu folds behind a button at the top right and the server load shows as four small dots. ([#60](https://github.com/SteveRodrigue/deedoop/pull/60))

### Changed

- Phones and narrow screens: the tabs, the "changes allowed" or "read-only" badge, Sign in or Sign out, and the theme switch move into a menu behind a ☰ button at the top right. It opens and closes with a tap, Enter or Space, and Escape or a tap elsewhere closes it.
- Phones: the CPU, RAM and I/O meters become four small dots (deedoop's CPU, deedoop's memory, the busiest disk and the whole server's CPU). Each dot fills from the bottom with the level and turns amber at 85%, so it reads without colour; tap them for the full details.

## [0.28.0] - 2026-12-01

The Review queues can be sorted by size, name, folder or date as well as by closeness, and remember the order you pick. ([#58](https://github.com/SteveRodrigue/deedoop/pull/58))

### Added

- **Order** menu on Review's photo and song/video queues: closest match first (the default), largest or smallest first, name or folder A to Z, newest or oldest first. The choice is saved per queue, and the keyboard keys (K, J, R, B, N, S) follow it.

### Changed

- Similar and re-encoded pairs carry their sort keys and an index per order, so the next pair still comes at once on a big index. Updating fills them in once (a few seconds per 100,000 pairs).

## [0.27.1] - 2026-12-01

Archives that were already read are no longer opened again by mistake, and the scan log says why one is. ([#56](https://github.com/SteveRodrigue/deedoop/pull/56))

Page numbers refresh again during a long scan instead of saying "Numbers below are from" a time hours ago. ([#57](https://github.com/SteveRodrigue/deedoop/pull/57))

### Changed

- The scan log says why an archive is opened again (for example after the photo EXIF bug fixed in 0.26.1).
- The "Updating in the background" line says when the count now running started, or that it waits for another count, and how long the last one took. Counts that take 30 seconds or more are noted in the container log.

### Fixed

- A disk that comes back after a reboot with another device number (btrfs and ZFS hand them out when they mount) no longer makes every file on it look changed: its archives are not opened again and its files keep their hashes.
- An archive read to the end is no longer lost when the index is busy while its contents are saved: saving waits and tries again, so a long Takeout zip is not read a second time by the next scan.
- While a scan ran, a page count that took a different time than the one before was outdated the moment it finished, so the counts started over and over, one at a time, and the "Updating in the background" line could show numbers hours old. A finished count now stays put for two minutes, or four times as long as it took.

## [0.27.0] - 2026-11-30

Write access only on chosen folders: `/mnt` stays read-only on Unraid, and
deedoop changes files only in the read/write paths you add for them
([#52](https://github.com/SteveRodrigue/deedoop/pull/52)).

### Added

- **Writable folders.** deedoop reads the container's mount table and lists, in
  **Setup > Changes to your files**, every read/write folder under `/mnt` it may
  change. Add one per folder to clean, same host and container path, on a disk
  path such as `/mnt/disk1/Photos`. A helper lists the disk paths that hold each
  share you scan.
- The **Changes** screen shows, before you confirm, how many marked copies will
  be skipped and why (outside the writable folders, a hardlink across folders,
  a folder deedoop's user cannot write); each such row says "read-only here".
  Skipped copies stay marked.
- `DEEDOOP_UMASK` (template **UMASK**, default `000`): mode of the folders
  deedoop creates on your shares (777, Unraid's convention; `002` gives 775).

### Changed

- Changes need a writable folder, no longer a read/write `/mnt`. A read/write
  `/mnt` still works, with a warning in Setup that it is broader than needed.
- The quarantine goes in the share folder on the file's disk as before, or at
  the top of the writable folder when only a subfolder is writable, so it is
  always a rename inside one mount.
- **Replace with a hardlink** needs the kept copy in the same writable folder
  (Linux refuses links between two mounts, even of one disk). A plan move
  between two writable folders is copied, checked and the original
  quarantined, instead of failing.
- A plan that copies a file from another device into a share writes it on a
  writable disk that already holds the share (the one with the most free
  space), never through `/mnt/user`.
- Unraid template and install guide: `/mnt` stays **Read Only - Slave**; new
  section [Let deedoop change files](docs/install-unraid.md#let-deedoop-change-files).

### Security

- Writable mounts under `/mnt/user` and `/mnt/user0` (Unraid's share layer)
  are never used: the same file is also its disk path, and changing it through
  both names can truncate it. Every change checks again, just before each file,
  that it is still inside a writable folder. This covers removing whole
  archives too.

## [0.26.1] - 2026-11-30

A scan no longer fails with "database is locked" after hours of reading, and a
photo with odd EXIF no longer costs the whole Takeout zip it is in ([#53](https://github.com/SteveRodrigue/deedoop/pull/53)).

### Fixed

- The scan's own process waits up to 15 minutes for the index's write lock
  instead of 1 minute. With the index on an array disk, another disk's batch of
  results or a copy of the write-ahead log could hold the lock for more than a
  minute, and the scan failed with `OperationalError: database is locked`.
- The regular write-ahead log shrink copies the log into the database first
  without blocking anyone, and only then cuts it back. Before, the cut did the
  copy itself while holding the write lock (up to 64 MB of random writes on the
  array).
- A photo whose EXIF holds a tag of an unexpected type (seen in a Google
  Takeout photo) is hashed instead of failing with `TypeError: bad operand type
  for abs(): 'bytes'`, which made the whole zip unreadable. The rotation is
  read from EXIF without rewriting it, for hashes and thumbnails. Any other
  error a photo inside an archive raises now marks only that photo.
- Archives that failed that way are opened again by the next scan.
## [0.26.0] - 2026-11-30

A small resource monitor in the header: CPU, memory and disk I/O at a glance ([#51](https://github.com/SteveRodrigue/deedoop/pull/51)).

### Added

- Every page's header shows deedoop's CPU and memory use and its disk reads and
  writes per second, with a small bar for the busiest disk. A click opens the
  details: deedoop next to the whole server (CPU, memory, disk read and write)
  and each busy disk with its read and write speed and how busy it is; on Unraid
  the drives are named as in Unraid (parity, disk 1, ...).
- The numbers come from the container's cgroup (v1 or v2) and `/proc`, are taken
  at most once a second however many pages are open, refresh every 3 seconds
  while a page is visible, and never read the index, so they stay quick while a
  scan holds the database. On a narrower window the monitor becomes three small
  upright bars.

## [0.24.0] - 2026-11-30

Remove every copy of a file you don't want at all, such as an old podcast stored twice ([#50](https://github.com/SteveRodrigue/deedoop/pull/50)).

### Added

- **Mark all for removal** on each group in Duplicates, next to "Keep the
  selected copy, mark the others for removal": every copy outside archives is
  marked and none is kept. The group shows a "no copy kept" pill.
- **Remove both** in Review, for photos and for songs and videos, with the
  keyboard shortcut **R**: both files are marked for removal when you send your
  Review decisions to the Changes screen, unless another decision keeps one of
  them.
- The Changes screen says plainly when no copy will be kept: a warning above the
  Remove button gives how many files and how much space, and each such file
  shows "no copy kept" instead of the kept copy. Quarantine and Undo work as
  before.

### Changed

- A mark can now have no kept copy (database upgrade, quick). Those files are
  still checked just before the change (unchanged since the scan) and skipped
  otherwise; "Replace with a hardlink" skips them, as there is nothing to link to.

## [0.22.0] - 2026-11-30

deedoop offers to remove an archive once every file in it is already on your disks ([#49](https://github.com/SteveRodrigue/deedoop/pull/49)).

### Added

- The Archives screen shows two coverage percentages for every archive and
  Takeout: **Exact** (byte-for-byte copies on disk, outside any archive) and
  **Exact or similar** (also the same photo with other metadata and similar
  photos). Both are rounded down, so 100% means every file.
- An archive at **100% exact** gets a "remove" link, and a card at the top
  offers to remove all of them at once. One at **100% exact or similar** is
  offered separately as "review", since removing it removes photo originals
  that exist on disk only as another version. The archive's own page says
  which level it reaches.
- Removal goes through the Changes flow: "Allow changes" must be on, the
  archive goes to the quarantine by default (undo until it is emptied) or is
  deleted when permanent delete is on. A multi-part Takeout goes as a whole,
  and the screen says how many of Google's JSON files go with it.
- Just before each archive is removed, deedoop checks again that it is
  unchanged since the scan and that every file inside still has an unchanged
  copy on disk at the confirmed level; otherwise that archive is skipped.

### Changed

- After any change on the Changes screen, archive coverage is worked out
  again, so an archive whose disk copy was just removed no longer shows 100%.

## [0.17.2] - 2026-11-30

Odd file names (not valid UTF-8) are handled the same way in zip, tar and 7z,
and one that still can't be saved costs only itself ([#48](https://github.com/SteveRodrigue/deedoop/pull/48)).

### Fixed

- Archive member names that aren't UTF-8 are read as Windows-1252 (Latin-1
  where a byte has no Windows-1252 meaning) in zip, tar and 7z files and in
  archives inside them, so `café.txt` from an old Windows backup shows as
  `café.txt` and still matches its copy on disk. The scan log says which
  archive had such names.
- A zip member whose name isn't the UTF-8 it claims marks only that member
  unreadable instead of the whole zip.
- A member that still can't be saved in the index is left out on its own, with
  a warning; the rest of the archive is kept (before, the whole archive was
  marked unreadable).
- A Google Takeout JSON whose title or description holds a stray `\ud800`
  escape no longer stops the archive, or the loose Takeout folder, it is in.
- A folder under `/mnt` whose name isn't valid UTF-8 isn't offered as a disk.

## [0.17.1] - 2026-11-30

One disk's error no longer stalls the scan ([#47](https://github.com/SteveRodrigue/deedoop/pull/47)).

### Fixed

- When a job failed on one disk, the queue stopped giving out jobs but kept
  running the job still in progress. With 2 slots, one disk went on walking
  while the others sat on "waiting for a free slot" with a slot free, and the
  error only showed once that walk ended. Now a failed job stops only its own
  disk: the error is logged at once, the disk shows "stopped by an error" with
  the reason, the other disks carry on, and the groups are still built. The
  scan then ends as failed with that error, so the next scan tries the disk
  again.
- A disk shows "waiting for a free slot" only when every slot is in use.
- Tar archives with names in an old encoding (Latin-1, like the test tars in a
  backup of Python's own folder) stopped the disk's archive phase: SQLite
  refused the names. They are now read as Latin-1 and indexed. An archive whose
  contents still cannot be saved is noted as unreadable, and the disk goes on.
- A file or folder whose name is not valid UTF-8 is skipped with a warning in
  the scan log, instead of stopping the disk's walk.

## [0.17.0] - 2026-11-30

Every video gets a thumbnail, even one the browser can't play ([#46](https://github.com/SteveRodrigue/deedoop/pull/46)).

### Added

- Videos now have thumbnails everywhere photos do: Browse (grid and list), the
  Duplicates lists, Organize and the file page. ffmpeg takes one frame from the
  middle of the video (a few seconds in when the length isn't known yet), so it
  works for AVI, WMV, FLV, MPEG-2, DivX, Xvid, MJPEG and anything else ffmpeg
  reads, whether or not a browser can play it. The frame is made once per video
  and cached with the other thumbnails (`DEEDOOP_THUMBS`), at most two at a
  time, and every thumbnail size is cut from it.
- The **Same recording** and **Re-encoded** groups on the Duplicates screen show
  that frame for each video copy.

### Changed

- A video the browser can't play shows its frame and "Can't play in the
  browser" instead of a broken player, on the file page and in the Review
  queue. deedoop decides from the type and the codec (an .mp4 or .mov holding
  DivX, Xvid, MJPEG or ProRes doesn't play either), and if the browser still
  refuses a video, the player is swapped for the frame.

## [0.16.0] - 2026-11-30

Google Takeout downloads are found by themselves, and archives have one clear setting ([#45](https://github.com/SteveRodrigue/deedoop/pull/45)).

### Added

- The archive scanner finds Google Takeout downloads on its own, wherever they
  are on the scanned shares: zip and tgz files named `takeout-…` are opened,
  and unzipped `Takeout` folders give their photos' dates. No folder needs to
  be set first. The Setup card says how many Takeout downloads the last scan
  found, with a link to the Archives screen.

### Changed

- Setup had two archive controls that looked alike: the "Archives and Google
  Takeout" scanner and, apart from it, "Open archives in every scanned folder".
  They are now one choice on the scanner card: **Google Takeout only**
  (default), **Every archive** (slower: every zip, tar and 7z is read in full
  once) or **Off**. Saved settings keep their meaning.
- "Takeout and archive folders" became "Other folders of archives to open",
  folded away on the same card: it is not needed for Takeout any more, only
  for other folders of zip backups. Folders already listed there still work.
- The Archives screen no longer asks for Takeout folders when nothing has been
  opened yet; it says that the next scan looks for them.
## [0.15.1] - 2026-11-30

Each disk moves on to its next phase on its own again ([#44](https://github.com/SteveRodrigue/deedoop/pull/44)).

### Fixed

- Before a phase, a disk looks through the index for the files that phase
  reads. Since 0.13.4 one search served every disk, so a disk that had just
  walked waited for the search another disk had started, then searched again,
  while the other disks waited for a slot: it looked like every disk waited for
  the last one. Now each disk searches for its own files and never waits for
  another disk. Only the three hashes that compare files across disks (quick,
  full and stream) still share one search, and a disk's own phase finishing no
  longer makes the other disks search again.
- The searches read the index in the order it is stored instead of hopping
  around it by file size. On an index on an array disk, that turns minutes of
  random reads into one pass; here they ran 2 to 8 times faster on a
  1.9-million-file test index.
- The dashboard counts (exact copies, same photo, reclaimable space) are worked
  out again as soon as the scan has rebuilt the groups. They used to wait for
  the end of the scan, so they showed 0 or old numbers while the scan was still
  finding similar photos.

### Changed

- Every phase and every disk shows that it is working, so nothing looks
  frozen:
  - A disk looking through the index shows as working: a spinner, the phase
    it is getting ready for, and how long it has been looking. It counts among
    the disks working in the scan header and the status bar.
  - The running pill and every working disk have a spinner (none while
    paused).
  - A working disk shows how long it has been in its phase and, once one file
    takes more than 10 seconds (a big Takeout zip, a long video), how long it
    has been on that file.
  - Big archives fill the progress bar as they are read, not only when each one
    ends.
  - The phases that run once for the whole scan show their step and a clock:
    building the groups (exact copies, photos, videos, music, archives),
    finding similar photos (loading the fingerprints, then a percentage while
    comparing them) and finding re-encoded songs and videos. The last scan's
    time for the phase shows next to it.

## [0.15.0] - 2026-11-30

A restart no longer starts a scan again by itself, and an unclean stop is reported ([#43](https://github.com/SteveRodrigue/deedoop/pull/43)).

### Changed

- A scan, benchmark or change that was running when deedoop stopped (an update, a
  reboot, a container stop) now waits on the Dashboard with **Resume** and
  **Dismiss** buttons, instead of carrying on by itself at the next start. The
  status bar on the other pages points to it. **Resume after a restart** in Setup
  (off by default) brings back the old behaviour. A scheduled scan interrupted
  this way is not started again the same day. Regrouping and emptying the
  quarantine still carry on.
- Pages still loading when deedoop is asked to stop get 5 seconds, so the stop
  is recorded before Docker's 10-second limit.

### Added

- deedoop notices when it did not shut down cleanly (a crash, a forced stop, a
  power cut): the Dashboard says so, even when no job was running, and the
  interrupted job's scan log gets a warning line. It uses a small marker file in
  `/config`, written once when deedoop starts and removed when it stops.

## [0.14.3] - 2026-11-30

The first count after an update no longer waits for a visit ([#42](https://github.com/SteveRodrigue/deedoop/pull/42)).

### Fixed

- After updating to 0.14.2 the Dashboard said "Counting in the background" for
  several minutes with every tile empty: no job had finished since 0.14.0, so
  no counts had been saved to show while new ones were worked out. At start,
  deedoop now works out and saves any count it has never saved, Dashboard
  first, without waiting for a page or a scan. This happens once. After that,
  every start shows the last numbers at once and refreshes them.
- After a job, the counts are worked out one after the other in a fixed order
  (Dashboard first), so a page that needs another count is never stuck behind
  all of them.

### Changed

- While a page has no numbers at all yet, it says that the first count can
  take a few minutes on a big index on an array disk.

## [0.14.2] - 2026-11-30

A second browser stays quick while a scan runs ([#41](https://github.com/SteveRodrigue/deedoop/pull/41)).

### Fixed

- With a scan running and the index on a busy array disk, a second browser (a
  phone watching the scan started on a PC) waited seconds to a minute for each
  page. Measured on a 1.9M-file index on a disk limited to 150 reads a second,
  with a scan reading and writing, the phone's Dashboard went from 21 s to
  0.3 s. What changed:
  - Pages and status-bar polls reuse their database connections instead of
    opening three or four new ones per request.
  - Signing in, signing out and account changes no longer make every count on
    every page be worked out again.
  - One background count at a time instead of two, so the pages' own small
    reads are not stuck behind them.
  - The check for ffmpeg's Chromaprint runs once when deedoop starts, never
    during a page load.
  - Browse remembers a folder's subfolders until a job starts or ends (and for
    five minutes at most while one runs), so opening a big folder again, or
    from another browser, reads nothing.

## [0.14.1] - 2026-11-29

Unraid's WebUI link works with HTTPS on ([#40](https://github.com/SteveRodrigue/deedoop/pull/40)).

### Fixed

- With `DEEDOOP_HTTPS=on`, plain `http://` on the web UI port did not answer,
  so the Docker tab's **WebUI** link (`http://[IP]:[PORT:8080]/`) opened nothing.
  The port now looks at the first byte of each connection: a TLS handshake is
  served as before, and plain HTTP gets only a `308` redirect to `https://` on
  the same host and port. No page, cookie or part of the request is sent back
  over plain HTTP, and there is still no HSTS.

## [0.14.0] - 2026-11-29

Every tab answers at once on a big index ([#39](https://github.com/SteveRodrigue/deedoop/pull/39)).

### Changed

- Tabs no longer wait for their heavy counts. On a two-million-file index,
  Checks took 10 s to open, Changes 8 s, Organize 4 s, the Dashboard 3 s and
  Review 1 s, and much longer from an array disk while a scan wrote. They now
  open in about a fifth of a second: the totals, counts and checks show from
  the last time they were worked out, a line at the top says they are updating
  (or still being counted, with placeholders), and htmx fills them in when they
  are ready, without reloading the page or touching a half-filled form.
- The counts are worked out again right after every scan, removal or move, so
  they are usually ready before you open a page, and kept in the index for the
  next start. While a scan runs they refresh at most every two minutes. Any
  change made from the web UI (marks, Review decisions, settings) refreshes
  them too. Page views themselves never write to the index (SC1).
- Organize builds its preview (up to 50,000 files) in the background: the
  form shows at once, and the preview appears when it is ready.
- The Changes screen's **Remove** button still shows the exact number of
  marked copies: it uses the saved count only when nothing changed since.

### Fixed

- Archives took 5 s to open on a big index: SQLite read every file to find the
  few archives. It now starts from the archives (milliseconds).
- Review's next pair was found by sorting every similar pair (a second on a
  big index); two new indexes let it read the closest pairs in order and stop.
- The Dashboard read the reclaimable total twice.

## [0.13.4] - 2026-11-29

A resumed scan no longer sits on "waiting for a free slot" ([#38](https://github.com/SteveRodrigue/deedoop/pull/38)).

### Fixed

- In the job queue, every disk looked for its files to read with a query of
  its own, and each one goes through the whole index. On a 2-million-file index
  on an array disk, two of them at once kept both slots on "looking for work"
  for many minutes while the other disks waited, which is what a scan resumed
  after a restart looked like. Each list is now found once for every disk and
  shared out. It is found again only when something it depends on changed: that
  disk's own files for most phases, and any disk's for the cross-disk hashes.
- Stop now ends such a query at once instead of waiting for it.

### Changed

- A disk waiting on that list says "finding files to read", and the scan log
  says how long finding it took when that was 10 seconds or more.

## [0.13.3] - 2026-11-29

Pages load at once after a restart in the middle of a scan ([#37](https://github.com/SteveRodrigue/deedoop/pull/37)).

### Fixed

- After a crash or a stop during a scan, the first page took seconds (or up to
  a minute, then failed) to load, and meanwhile nothing else answered, not even
  the health check. The resumed scan was writing, and the sign-in check of
  every request waited for its write lock inside the web server's main loop.
  The checks now run in a worker thread, and noting a visit on the session
  never waits for a scan: it is skipped and tried on the next page.
- Saving the shares in Setup no longer waits for a scan in the main loop either.

### Changed

- The start-up page says "deedoop is getting its database ready" and covers a
  restart after a stop mid-scan, not only an update. When the database cannot
  be opened (a damaged index file, another container holding it, permissions),
  it says so and what to do, instead of waiting forever. The raw error stays in
  the container log only (SC8).

## [0.13.2] - 2026-11-29

Steadier time left for each phase ([#36](https://github.com/SteveRodrigue/deedoop/pull/36)).

### Changed

- The time left for a phase now comes from how long the part already done
  took: X% done in Y minutes leaves Y × (100 − X) / X. It used to follow the
  speed of the last few seconds, which jumped about because files take very
  different times to read. The same rule applies to each disk's phase in the
  job queue and to the scan's total when the busy disks share a phase. Under
  1% done the estimate is marked "(rough)"; under 0.1% there is none yet, and
  the card shows how long the phase took in the last scan instead.

## [0.13.1] - 2026-11-29

Gentler on servers without a cache pool ([#35](https://github.com/SteveRodrigue/deedoop/pull/35)).

### Added

- `DEEDOOP_THUMBS` and `DEEDOOP_THUMB_CACHE_MB` move and cap the thumbnail
  cache; `/tmp/deedoop-thumbs` keeps it in RAM. The Unraid template has it under
  advanced settings.
- **An in-app guide** (`/guide/array`) for an index on an array disk: what it
  costs (parity writes, the shared parity disk, reads and writes on one disk),
  what deedoop does on its own, this server's setup with what to change, and
  the workarounds best first. Linked from a line on the Dashboard and from the
  Setup warning, both shown only when the index is on the array.
- The Unraid guide has a "No cache pool" section.

### Changed

- When the index is on an array disk, a scan keeps new files and hashes in
  memory and writes them about once a minute, SQLite copies its log into the
  database about once a minute instead of every 4 MB, and progress is saved
  every 15 seconds instead of 5. The scan log's first line says so.
- Setup's warning about an index on the array suggests an SSD outside the array
  and a direct disk path, instead of a cache pool only.

## [0.13.0] - 2026-11-29

Each disk starts its next scan phase as soon as it is done with the last one
([#33](https://github.com/SteveRodrigue/deedoop/pull/33)).

### Changed

- **Scans are a queue of jobs, one phase on one disk each.** The parallel-disk
  setting is the number of jobs that run at once, never two on one disk. When a
  job ends, the free slot takes the next ready job, earliest phase first: with
  2 at a time and 4 disks, disk 1 reads its photos while disk 4 is still
  walking. Before, every disk had to finish a phase before any disk started the
  next one. One disk at a time works as before, phase by phase.
- The quick hash, the full hash and the stream hash compare files across disks.
  A disk runs them with what the index knows when it gets there, and gets a
  short **catch-up** job when another disk later finds files that could match.
  Building the duplicate groups still waits for every disk.
- The status card shows each disk's own phase (**phase 7 of 12**), progress and
  time left. The scan as a whole shows as a range (**phases 2 to 7 of 12**,
  "2 disks working"), and each segment of the bar fills as disks get through
  it. When the busy disks are in the same phase, the totals and the time left
  are added up as before. The status bar on other pages shows the range too.
- The scan log has a line per disk and phase, with its files and how long it
  took. The next scan's "last scan" hint uses the slowest disk.
- On a phone, the disk table shows the disk, its state and phase, and progress.

## [0.12.0] - 2026-11-28

Scans share the server with your other containers ([#32](https://github.com/SteveRodrigue/deedoop/pull/32)).

### Added

- **Setup > Disk mode > Sharing the server.** **Gentle** (the default) reads at
  the idle I/O priority, so other programs waiting on a disk go first, caps
  each disk at 40 MB/s (you set the number) and writes the index every 10
  seconds instead of every 2. **Full speed** reads as fast as the disks allow,
  still at the lowest normal I/O priority. The scan log's first line says which
  one a scan uses.
- Setup warns when the index database is on an array disk (every write also
  updates parity) and suggests mapping `/config` to the pool directly when it
  goes through `/mnt/user`.
- The Unraid guide has a section on sharing the server with other containers.

### Changed

- While gentle, the benchmark proposes at most 2 disks at once, and says what it
  would propose at full speed. Benchmarks from before this version are read the
  same way, so a saved proposal of 4 disks now shows 2.
- The benchmark itself still runs at full priority, so it measures the disks.

## [0.11.1] - 2026-11-28

### Changed

- The documentation is reorganized: the README is short (what deedoop is,
  screenshots, a quick install and links), the release history moved here, the
  plans to [ROADMAP.md](ROADMAP.md), and the guides to `docs/`:
  [features](docs/features.md), [configuration](docs/configuration.md) and
  [development](docs/development.md). No change to the app.

## [0.11.0] - 2026-11-28

Browse is quick on a big index ([#30](https://github.com/SteveRodrigue/deedoop/pull/30)).

### Changed

- Browse shows the first 100 files at once and the next ones a page at a time
  (**Show more**), instead of sorting a whole share for the first page.
- The search count (capped at 100,000) and the filter lists load just after the
  page is shown; the filter lists are cached until a scan starts or ends.
- Folder and search queries use the folder index. On about 2 million files,
  switching to Browse took 2 to 5 seconds even with no scan running.

### Fixed

- The Music view listed one "artist" per song.

## [0.10.4] - 2026-11-28

The benchmark proposal is shown next to the current Disk mode
([#29](https://github.com/SteveRodrigue/deedoop/pull/29)).

### Added

- The benchmark card has a Now / Proposed table for the disk mode, disks read at
  once and hash threads, with each change highlighted. **Apply N changes** shows
  only when something would change, and the confirmation lists each change.
- Never benchmarked: Disk mode says so with a **Run benchmark** shortcut, and the
  dashboard suggests it (**Run benchmark** / **Not now**).

### Fixed

- A one-disk-at-a-time proposal no longer overwrites the saved parallel disk count.
- Starting a benchmark during a scan says why it did not start, instead of
  "Benchmark started".

## [0.10.3] - 2026-11-28

### Security

- Adding a custom folder checks that it is inside `/mnt` before touching the
  filesystem (CodeQL alert 33, rule SC7), with a test for `..` escapes and a
  sibling folder named like the mount
  ([#28](https://github.com/SteveRodrigue/deedoop/pull/28)).

## [0.10.2] - 2026-11-28

### Changed

- The README screenshots show the current look. `scripts/screenshots.py`
  rebuilds them from a demo array; Playwright is only needed for this script
  ([#27](https://github.com/SteveRodrigue/deedoop/pull/27)).

## [0.10.1] - 2026-11-28

### Fixed

- After an update, deedoop answers from the first second with an "Upgrading the
  database" page that says which step is running, instead of looking dead for
  many minutes while a large write-ahead log is folded in and new indexes are
  built. `/healthz` answers while it starts, and a scan carries on as soon as the
  database is ready ([#26](https://github.com/SteveRodrigue/deedoop/pull/26)).
- The install guide says the first start after an update can take a while, and
  not to restart the container.

## [0.10.0] - 2026-11-28

Pull requests #20 to #24 shipped while the version still said 0.9.0; 0.10.0 is
the first version label that includes them.

### Added

- The footer shows the version, the build's commit and date, with links to the
  repository and the commit; `/api/status` reports them too
  ([#25](https://github.com/SteveRodrigue/deedoop/pull/25)).
- A status bar at the bottom of every page but the Dashboard while a job runs:
  phase, percentage, speed and time left
  ([#22](https://github.com/SteveRodrigue/deedoop/pull/22)).
- A first-scan warning: the first scan of a large array can take days.
- Rescans show how long each phase took last time, and finished scans show how
  long they took.
- A save confirms with a floating pill, and the page keeps its scroll position.
  Confirmations leave after 5 seconds; errors stay until closed
  ([#21](https://github.com/SteveRodrigue/deedoop/pull/21)).
- A warning on every page when changes are allowed but `/mnt` is read-only.

### Changed

- First run in two steps: the setup code first, with directions to the Unraid
  log, then the account form. The page never carries the code
  ([#20](https://github.com/SteveRodrigue/deedoop/pull/20)).
- The install guide has one action per step and says where each step happens,
  and spells out the GitHub token type, scope and expiry.
- Scans and other jobs run in their own low-priority process, so pages stay quick
  during a scan. A job process that dies is recorded as failed with a message.
- Dashboard and per-disk totals are much faster on a big index (8 s to 0.1 s on
  2 million files).
- Starting a scan with nothing selected says so and links to Setup; a scan
  started while another job runs is queued behind it.
- The live scan view refreshes every second, with files per second or MB per
  second, and long paths keep their end (`.../folder/file.ext`).
- The Plans tab is now **Organize**; old links keep working
  ([#23](https://github.com/SteveRodrigue/deedoop/pull/23)).
- Square cards with a 45-degree cut at the bottom right and a teal mark on the
  top-left corner; pills and toggles stay round
  ([#24](https://github.com/SteveRodrigue/deedoop/pull/24)).
- The thumbnail cache is capped at 1 GB, oldest first.
- Damaged-metadata warnings from photos go to the scan log once per file, with
  its path, instead of filling the container log.

### Fixed

- The database's write-ahead log is capped at 64 MB (it reached 6.7 GB during a
  first scan).

## [0.9.0] - 2026-11-26

deedup is now **deedoop**, with the Ledger design
([#16](https://github.com/SteveRodrigue/deedoop/pull/16)).

### Added

- The deedoop logo (the second e and o greyed, like a duplicate row) and the
  Ledger palette, checked for colour blindness, in light and dark themes.
- A private Unraid install: the template in `unraid/deedoop.xml` with its icon,
  [docs/install-unraid.md](docs/install-unraid.md), and tests for the template
  ([#19](https://github.com/SteveRodrigue/deedoop/pull/19)).
- README logo and screenshots ([#17](https://github.com/SteveRodrigue/deedoop/pull/17)).

### Changed

- The image is `ghcr.io/steverodrigue/deedoop`, and variables start with `DEEDOOP_`.
- GitHub Actions bumped: checkout 7.0.1, login-action 4.8.0, codeql-action 4.39.4
  ([#18](https://github.com/SteveRodrigue/deedoop/pull/18), combining Dependabot
  #9 to #12).

### Removed

- The upgrade path from the old deedup name ([#17](https://github.com/SteveRodrigue/deedoop/pull/17)).

## [0.8.0] - 2026-11-26

Milestone 8: re-encoded songs and videos
([#15](https://github.com/SteveRodrigue/deedoop/pull/15)).

### Added

- Audio fingerprints (Chromaprint, built into ffmpeg) of a song's first 2
  minutes, and a 12-frame pHash for videos, to find a FLAC converted to MP3 or a
  video re-encoded by a phone or Plex.
- The **Re-encoded songs and videos** method on the Duplicates screen. These are
  suggestions and are not counted in the reclaimable total.
- A **Songs and videos** queue on the Review screen, with players, the fields
  that differ, the match strength and a suggested keeper. Decisions survive
  rescans and moves.
- The **Find re-encoded songs and videos** switch in Setup.

## [0.7.5] - 2026-11-26

Milestone 7.5: HTTPS and scan progress
([#14](https://github.com/SteveRodrigue/deedoop/pull/14)).

### Added

- Built-in HTTPS (`DEEDOOP_HTTPS=on`): your certificate from the `tls` folder,
  otherwise a self-signed one whose fingerprint Setup shows. TLS 1.2 and 1.3
  only. New dependency: `cryptography`.
- Scan progress: start time, time running, **phase x of y**, and the time left in
  the phase.
- The scan log (Dashboard > Full log): each phase with its duration, and every
  file or folder that could not be read, for the last 30 jobs.

## [0.7.0] - 2026-11-26

Milestone 7: video and audio, and scanners you can turn off
([#8](https://github.com/SteveRodrigue/deedoop/pull/8), landed on main by
[#13](https://github.com/SteveRodrigue/deedoop/pull/13)).

### Added

- ffprobe details for videos and songs: duration, codecs, resolution, bitrate
  and tags.
- **Same recording, other tags**: a stream hash that leaves tags, cover art and
  the container out, to find a retagged song or a remuxed video. These copies
  count towards reclaimable space.
- In Browse, filters by artist, codec and length, a **Music** view, and players
  on file pages.
- The scanner registry: photos, videos, music and audio, and archives each have a
  switch in Setup. With all of them off, deedoop compares raw contents only.

## [0.6.5] - 2026-11-26

Milestone 6.5: hardening and sign-in
([#7](https://github.com/SteveRodrigue/deedoop/pull/7)).

### Added

- One admin account, created on first start with a one-time setup code from the
  container log. Argon2id passwords, expiring sessions, and a throttle after five
  wrong passwords.
- Read-only unless signed in: every change needs the admin. An admin switch
  decides what signed-out visitors see.
- The password is asked again for risky changes after 10 minutes.
- A security log of sign-ins and changes in Setup.
- `deedoop reset-password` from the container.

### Security

- CSRF protection on every change, security headers, and the secure coding rules
  SC1 to SC10 ([docs/secure-coding.md](docs/secure-coding.md)) enforced by ruff
  and tests in CI. The container runs locked down.

### Removed

- Basic auth. An old `DEEDOOP_PASSWORD` becomes the admin password on first start.

## [0.6.0] - 2026-11-25

Milestone 6: remove duplicates and apply plans
([#6](https://github.com/SteveRodrigue/deedoop/pull/6)). Write access to `/mnt`
was turned on only after the maintainer's OK.

### Added

- The **Changes** screen: mark the copy to keep in each group, or whole filtered
  lists at once, and confirm.
- Quarantine by default (rename into a hidden folder on the same disk, 30 days,
  **Undo**), hardlinks for copies on the same disk, and opt-in permanent delete.
- Checks just before each change: the file is unchanged and the kept copy is
  still there and still the same.
- Applying saved plans.
- Changes need both **Allow changes** in Setup and `/mnt` mounted read-write.

## [0.5.0] - 2026-11-25

Milestone 5: organize files, preview only
([#5](https://github.com/SteveRodrigue/deedoop/pull/5)).

### Added

- Move rules such as `Photos/{year}/{month}/{name}`, with a preview of where
  every file would go, disk-aware moves, saved plans and CSV export.

## [0.4.0] - 2026-11-25

Milestone 4: similar photos ([#4](https://github.com/SteveRodrigue/deedoop/pull/4)).

### Added

- pHash and dHash for every photo, loose or in an archive, to find recompressed
  and resized copies such as Google "Storage saver".
- The **Review** queue with keyboard answers (K, J, B, N, S), stored against the
  image data so they survive rescans.

## [0.3.0] - 2026-11-25

Milestone 3: archives and Google Takeout
([#3](https://github.com/SteveRodrigue/deedoop/pull/3)).

### Added

- Zip, tar and 7z members are read in place, never extracted, and join the
  duplicate report.
- The **Archives** screen: how much of each Takeout is already on disk, with
  multi-part Takeouts shown as one and JSON sidecars matched to their photos.
- Local CI (`make ci`).

## [0.2.0] - 2026-11-25

Milestone 2: photos and metadata ([#2](https://github.com/SteveRodrigue/deedoop/pull/2)).

### Added

- Photos that differ only in their metadata, compared on their image data.
- ExifTool metadata, **Browse** with thumbnails and filters, and file pages.
- Light and dark themes.

## [0.1.0] - 2026-11-25

Milestone 1: exact duplicates, report only
([#1](https://github.com/SteveRodrigue/deedoop/pull/1)).

### Added

- Setup with Unraid shares, disks and pools; scans read each disk, one at a time
  by default, with an optional parallel mode and a benchmark.
- Tiered hashing (size, then a quick hash, then BLAKE3) and an incremental
  SQLite index.
- The duplicate report with filters and CSV or JSON export.

[0.11.1]: https://github.com/SteveRodrigue/deedoop/pulls
[0.11.0]: https://github.com/SteveRodrigue/deedoop/pull/30
[0.10.4]: https://github.com/SteveRodrigue/deedoop/pull/29
[0.10.3]: https://github.com/SteveRodrigue/deedoop/pull/28
[0.10.2]: https://github.com/SteveRodrigue/deedoop/pull/27
[0.10.1]: https://github.com/SteveRodrigue/deedoop/pull/26
[0.10.0]: https://github.com/SteveRodrigue/deedoop/pull/25
[0.9.0]: https://github.com/SteveRodrigue/deedoop/pull/16
[0.8.0]: https://github.com/SteveRodrigue/deedoop/pull/15
[0.7.5]: https://github.com/SteveRodrigue/deedoop/pull/14
[0.7.0]: https://github.com/SteveRodrigue/deedoop/pull/13
[0.6.5]: https://github.com/SteveRodrigue/deedoop/pull/7
[0.6.0]: https://github.com/SteveRodrigue/deedoop/pull/6
[0.5.0]: https://github.com/SteveRodrigue/deedoop/pull/5
[0.4.0]: https://github.com/SteveRodrigue/deedoop/pull/4
[0.3.0]: https://github.com/SteveRodrigue/deedoop/pull/3
[0.2.0]: https://github.com/SteveRodrigue/deedoop/pull/2
[0.1.0]: https://github.com/SteveRodrigue/deedoop/pull/1
