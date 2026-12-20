# What deedoop does

A tour of every feature. For setup see [install-unraid.md](install-unraid.md) and [configuration.md](configuration.md); for when each one arrived, see the [changelog](../CHANGELOG.md).

## In short

**Scanning**

- [Pick what to scan](#setup-screen) on the Setup screen: shares, disks, extra folders, exclusions, a schedule.
- [Reads each disk directly](#reads-the-disks-not-mntuser), so every file knows its disk.
- [One disk at a time](#one-disk-at-a-time-by-default), or a parallel mode with a benchmark that proposes the setting.
- [Gentle by default](#gentle-by-default): gives way to Jellyfin and your other containers.
- [Opens only what it must](#lazy-tiered-hashing): a file with a unique size is never read.
- [Rescans read only what changed](#incremental-index), and [deleted files leave the index](#deleted-files-leave-the-index).
- [Keeps its index small](#compact-index) by itself when nothing else is running.
- [Never restarts work behind your back](#restarts) after an update or a crash.
- [Waits for parity checks](#waits-for-parity-checks).
- [Turn off what you don't need](#scanners-you-can-turn-off): photo, video, music and archive analysis.
- [Shows progress, time left and a detailed log](#scan-progress-and-log).
- [Shows how hard the server is working](#resource-monitor) in every page's header.

**Finding duplicates**

- [Honest numbers](#honest-numbers): hardlinks and empty files never count as waste.
- [A report](#report) sorted by space you can free, with filters and export.
- [The same photo with other metadata](#same-photo-different-metadata) is still a copy.
- [Similar photos](#similar-photos) (resized, recompressed) go to a Review queue you answer with the keyboard.
- [Songs and videos with other tags](#videos-and-music) are found bit for bit.
- [Re-encoded songs and videos](#re-encoded-songs-and-videos), and other versions of the same song.
- [Checks](#checks): the same path on two disks, and unreadable files.

**Archives and Google Takeout**

- [Takeout and other archives are read in place](#reading-archives-and-takeout), never extracted.
- [Remove an archive](#removing-archives-that-are-already-on-disk) once everything in it is already on your disks.
- [Duplicati backups](#duplicati-backups) are read through their own catalogs: files kept twice, by two backups, or already on disk.

**Browsing**

- [Every tab answers at once](#every-tab-answers-at-once): totals are saved by jobs, not counted by pages.
- [Metadata](#metadata) from ExifTool, and [file pages with thumbnails](#file-details-and-thumbnails).

**Organizing and removing**

- [Organize files](#organize-files) into folders by date or camera, with a full preview first.
- [Remove duplicates safely](#remove-duplicates-and-apply-plans): a 30-day quarantine with Undo, checks before every file.

**Access and look**

- [Sign-in and read-only mode](#sign-in-and-read-only-mode), and [built-in HTTPS](#built-in-https).
- [Light and dark themes](#light-and-dark-themes).

## Scanning

### Setup screen

Lists your Unraid shares, disks and pools. Tick the shares to scan, add other folders (for example on an unassigned device), and set exclusions, the disk mode and a nightly schedule.

### Reads the disks, not `/mnt/user`

A share is scanned as its folder on each disk (`/mnt/disk1/Photos`, `/mnt/disk2/Photos`, …), so every file knows its disk. The report still shows the `/mnt/user/...` path you know.

### One disk at a time by default

Only one array disk works at once.

A **parallel mode** reads several disks at once, as a **queue of jobs** (one phase on one disk each):

- A disk starts its next phase as soon as it is done with the last one, without waiting for the other disks, and never more disks at once than the setting says.
- The quick, full and stream hashes compare files across disks, so a disk that got there early gets a short catch-up job when another disk later finds files that could match.
- Only building the duplicate groups waits for every disk.

A **benchmark** measures each disk alone and in combinations, plus hashing speed, and proposes the setting. Setup shows the proposal next to the current one, with each change highlighted, and applies it in one click.

### Gentle by default

A scan gives way to your other containers:

- It reads at the lowest I/O priority.
- It keeps each disk about 50% busy. You choose the number, and deedoop slows down when another container keeps the disk busier. You can choose a fixed MB/s cap instead.
- It stops reading a disk while another app such as Jellyfin reads it, until the disk has been free for 15 seconds. Its other disks carry on.
- It runs ffmpeg with one thread.
- It drops every file it read from the memory cache, so other apps' cached files stay.
- It writes its index less often.

**Full speed** removes the limit. While gentle, the benchmark proposes as many disks as fit at that pace within what the controller and CPU delivered, often all of them (2 at most with a fixed MB/s cap).

Setup warns when the index sits on an array disk or goes through `/mnt/user`; see [Sharing the server](install-unraid.md#sharing-the-server-with-other-containers). With the index on an array disk (no cache pool), scan results wait in memory and are written about once a minute. An in-app guide, linked from the Dashboard, explains the cost and checks your setup.

### Lazy, tiered hashing

1. Files are grouped by size. Files with a unique size are never opened.
2. Only same-size files get a quick hash (first and last 64 KB).
3. Only those that still match get a full BLAKE3 hash.

### Incremental index

A SQLite index in `/config` remembers size, mtime and inode.

- A rescan walks folders and rereads only new or changed files. It writes only what changed: an unchanged file costs no write.
- With the same settings as the last scan, the later steps (photo, song and archive analysis, duplicate groups) look only at the files that changed since. A rescan that finds nothing new skips them and keeps the last results.
- Changing a setting that affects results (a scanner, a folder, a match method) makes the next scan look at every file again.
- Stopped scans pick up where they left off.

### Deleted files leave the index

Once a rescan has walked a whole folder, every file it did not find is dropped from the index with everything known about it: its hashes, photo, song and video details and fingerprints, archive contents, similar pairs, duplicate groups and marks. Thumbnails follow within the hour, and review decisions that no file needs any more go at the end of the scan.

The scan log says how many on each disk (**disk2: 120,431 files, 52 new, 3 changed, 41 no longer on disk**). A share folder deleted from a disk that is still there is dropped as a whole.

Nothing is dropped:

- for a disk that is missing, unmounted or failed (its folders are not walked, or cannot be opened),
- for a folder that could not be read,
- for a stopped walk,
- for an empty custom folder (an unassigned device that is not mounted leaves one behind).

A file removed to the quarantine stays in the index while **Undo** can still bring it back.

### Compact index

SQLite reuses the space deleted rows leave, but the file only gets smaller when it is compacted. deedoop does that by itself when nothing has happened for 10 minutes: no scan or other job queued or running, and no form sent.

- It gives free space back a few megabytes at a time, in short paused steps. Older indexes created without incremental auto-vacuum keep their free pages in place to reuse for later writes instead of running a full unpauseable `VACUUM`.
- Pages keep working meanwhile. A scan, any other job or a saved form stops it at once, and it is tried again after the next quiet spell.

Song and video fingerprints are kept in a table of their own instead of being copied into an index no query used, which made a music library's index about a third smaller.

### Restarts

A scan or change that was running when deedoop stopped (an update, a reboot, a crash) does not start again by itself. The Dashboard shows a notice with **Resume** (carry on where it stopped) and **Dismiss** (leave it stopped), and the other pages' status bar points to it. Tick **Resume after a restart** in Setup to have jobs carry on by themselves instead.

deedoop keeps a small marker file in `/config` while it runs and removes it when it shuts down cleanly. After a crash, a forced stop or a power cut it says so on the Dashboard, even if no job was running, and writes it in the job's scan log.

A scheduled scan interrupted this way is not started again the same day. Regrouping and emptying the quarantine always carry on.

### Waits for parity checks

While Unraid runs a parity check, parity sync, data rebuild or disk clear:

- a running scan or change pauses and carries on by itself when it ends,
- new jobs wait in the queue,
- the status bar and the Dashboard say so, with Unraid's progress,
- the benchmark can't be started, and a running one stops (its numbers would be wrong).

A check Unraid pauses itself (Pause button, Parity Check Tuning plugin) lets deedoop carry on, and **Run anyway** shares the disks this time.

It needs Unraid's `/var/local/emhttp` mounted read-only (the template's **Unraid array status**); deedoop reads only its `mdResync…` fields. Setup turns it off and shows whether deedoop sees the array status. See [Parity checks](install-unraid.md#parity-checks).

### Scanners you can turn off

Exact copies are always found. Photos, videos, music and audio, and archives are each a scanner with its own switch on the Setup screen.

- Turn one off and its scan steps are skipped, and its duplicate groups and marks are dropped straight away.
- Turn them all off and deedoop compares raw file contents only.
- A scanner whose tools are missing from the container says so and is skipped.

### Scan progress and log

**The status card** shows:

- when the scan started and how long it has run,
- a **stage table**: one row per disk, one column per stage (Walk, Photos, Archives, Quick hash, …, Group). Each cell shows how long the disk took for that stage, a bar while it works on it, or that it had nothing for it. Point at a stage's name (or tap it on a phone) to see what it does and where Setup turns it on or off. [Scan stages and slots](scan-stages.md) explains the table and how disks share the slots,
- for each disk at work, how far its stage is, in files or bytes,
- a **time left for the phase**,
- the last few log lines while a scan runs.

The time left comes from how long the part already done took: X% done in Y minutes leaves Y × (100 − X) / X, so it drifts instead of jumping with each file. It counts only time spent working (pauses are left out). Under 1% done it is marked rough, and before that the card shows how long the phase took in the last scan. While deedoop walks folders, the total is the last scan's file count. Later phases depend on what earlier ones find, so there is no ETA for the whole scan.

**The scan log** (Dashboard > Full log) lists each phase on each disk with its duration, the files to read, and every file or folder that could not be read, for the last 30 jobs. A running job never goes quiet for long:

- Each disk (or the step a whole-job phase is on, such as **Building duplicate groups › archives sharing content**) gets a **progress line** after a minute and then every 5 minutes: how far, how fast, the time left, the current file.
- When nothing has moved for 2 minutes, a **still working** line says why when deedoop knows (one big file, a database query still running, a wait for the index write lock, a disk left to another program, the search for the files to read). It repeats at 5 minutes and every 5 minutes after, for as long as it stays quiet.
- Each step of the duplicate groups and of a Change gets a line with how long it took.
- A step that runs three times as long as the last time (and at least 10 minutes) gets a warning. After 30 minutes without progress the container log also gets every thread's stack, for a bug report.

Lines are capped at 30 a minute; the index keeps a long job's first 200 and latest 2,000 progress lines. Filter the log to everything, everything but progress lines, or warnings and errors. A long log shows its first 500 lines and the latest. **Setup › Job log** sets how chatty it is: Quiet, Normal (the default) or Detailed.

The same lines go to the container log (`docker logs`, the Unraid log icon), prefixed with the job's number.

**Work outside any job** says it is still at work too. Upgrading the database at start-up, folding a large write-ahead log and compacting the index write a **still working** line after 2 and 5 minutes and every 5 after. The Log page's **deedoop itself** entry shows the latest 500 lines of that work since deedoop started (the database upgrade, compaction, a job's process that stopped, a stalled job's stack), never a sign-in message or a setup code.

### Resource monitor

The header of every page shows how hard the server is working: deedoop's CPU and memory and its disk reads and writes per second, with a small bar for the busiest disk.

Click it for details: deedoop next to the whole server (CPU, memory, disk read and write), then each busy disk with its read and write speed and how busy it is. On Unraid the drives are named as in Unraid (parity, disk 1, …).

The numbers come from the container's cgroup and `/proc`. They are refreshed every 3 seconds while a page is open (not while the tab is hidden) and never read the index, so they stay quick during a scan.

- On a narrower window it becomes three small upright bars (CPU, memory, busiest disk).
- On a phone it shrinks to four small dots (deedoop's CPU, deedoop's memory, the busiest disk and the whole server's CPU) that fill from the bottom with the level and turn amber at 85%. Tap them for the details.

## Finding duplicates

### Honest numbers

Hardlinks are recognised as one copy and never counted as wasted space. Empty files are ignored.

### Report

Duplicate groups sorted by reclaimable space, filters by type, disk, path and size, and CSV or JSON export.

### Same photo, different metadata

A date fix, a GPS tag or a photo manager's keywords no longer hide a copy.

- JPEGs are compared on their compressed image data, with EXIF, XMP, IPTC, ICC, embedded thumbnails and comments skipped.
- PNG, HEIC/HEIF, WebP, AVIF, TIFF and BMP are compared on their decoded pixels.

The report shows both photos side by side with the fields that differ highlighted. Recompressed or resized copies (Google "Storage saver") are covered by [similar photos](#similar-photos).

### Similar photos

Every photo, loose or inside an archive, gets two 64-bit perceptual hashes (pHash and dHash), computed on a small greyscale copy with its EXIF rotation applied. A Google "Storage saver" copy, a resized export or a re-saved JPEG still matches its original.

Close pairs are found with multi-index hashing, a fixed-size step at a time, and saved a range of photos at a time. The search uses a few hundred MB of memory however many photos or pairs there are (about 300 to 400 MB for 1.3 million photos), and a rescan that changed nothing writes nothing.

**The Review screen** shows each pair side by side with:

- the fields that differ highlighted,
- the distance,
- supporting hints (same date taken, same shape, same name),
- a suggested keeper (highest resolution, then largest file, then earliest date).

Answer with the keyboard:

| Key | Answer |
| --- | --- |
| **K** | keep left |
| **J** | keep right |
| **R** | remove both |
| **B** | same photo, but keep both |
| **N** | not the same photo |
| **S** | decide later |

Decisions are stored against the photos' image data, so they survive rescans, renames and moves, and a pair marked "not the same photo" never comes back. Review itself moves and deletes nothing; your decisions can be sent to the [Changes screen](#remove-duplicates-and-apply-plans). Similar matches are suggestions and are not counted in the reclaimable total.

The match closeness (0 to 10, default 8) is set on the Review or Setup screen.

Choose the queue's **Order**: closest match first (the default), largest or smallest first (by the larger file of the pair), name or folder A to Z, or newest or oldest first (by the left file's date taken, else its modified date). The choice is remembered for each queue, and the keys work in that order. Each order reads its own index, so the next pair comes at once on a big index.

In the Archives screen, Takeout photos that exist on disk only as a similar copy are counted apart.

### Videos and music

ffprobe reads every video and song's headers: duration, codecs, resolution, frame rate, bitrate, channels, sample rate and, for music, artist, album, title, track, year, genre and cover art. Play songs and videos on their file page.

Files that share a stream layout and a length with another file, and aren't already plain exact copies, get a **stream hash**: a hash of their compressed audio and video packets with tags, cover art, chapters and the container left out (`ffmpeg -c copy -f streamhash`).

The **Same recording, other tags** method on the Duplicates screen groups, with the fields that differ highlighted:

- a song retagged by a music manager,
- a FLAC with new album art,
- a phone video whose date was fixed,
- an MKV remuxed to MP4.

These copies are bit-for-bit the same recording, so they count towards reclaimable space. The suggested keeper has the most complete tags. Removing one reads both files again and checks that the streams still match.

Broken or unusual files keep their exact-copy matching and show the reason on their page.

### Re-encoded songs and videos

A song converted from FLAC to MP3, or a video shrunk by a phone or re-encoded by Plex, is not the same bytes or the same streams. deedoop fingerprints what they sound and look like instead. Matching only reads the stored fingerprints, so it costs no disk reads and nothing leaves the server.

**Songs** of 10 seconds or more get an audio fingerprint of their first 2 minutes (Chromaprint, the AcoustID algorithm, built into ffmpeg). Two songs match when their fingerprints agree on at least 85% of bits at the best offset:

- Songs whose lengths are within 3 seconds are tried at every offset up to about 5 seconds (a re-encode).
- Any two songs are also tried where their fingerprints line up best, anywhere in the first 2 minutes, when they have at least 30 seconds in common (or all of the shorter one). This finds **other versions of the same song**: a radio edit and the album track, a remaster, a copy with extra silence or a cut intro, a song cut from a longer file. Review labels them **Other version** and says how much longer one copy is.
- A copy played faster or slower is not found.

**Videos** of 1 second or more get a 64-bit pHash of 12 frames spread over their length, with near-blank frames left out. They match when their lengths are within 20% and at least 60% of frames are within 10 bits of each other, allowing a shift of one frame. Heavily trimmed videos that change quickly may be missed, because frames are taken at the same fractions of each length.

**The Review screen** has a **Songs and videos** queue like the photo one: both copies with players, the fields that differ highlighted, the match strength, the space keeping the suggested copy frees, and a suggested keeper (lossless first, then the higher bitrate or resolution, the longer length, then the more complete tags). Answer with the same keys as photos (**K**, **J**, **R**, **B**, **N**, **S**), in the same orders (here the date is the file's modified date). Decisions are stored against the fingerprints, so they survive rescans and moves.

The Duplicates screen lists them as **Re-encoded songs and videos**. They are suggestions and are not counted in the reclaimable total. "Keep left / right" decisions join the Changes screen with the photo ones. Turn it off with **Find re-encoded songs and videos** in Setup.

### Checks

Files that exist at the same path on two disks (Unraid shows only one of them in `/mnt/user`), and files that could not be read.

## Archives and Google Takeout

### Reading archives and Takeout

deedoop finds your Google Takeout downloads by itself, with nothing to set first:

- Every `takeout-….zip` or `.tgz` on the scanned shares is opened, wherever it is.
- Unzipped `Takeout` folders give their photos' dates from the JSON files Google puts beside them.

On the archive scanner card in Setup, choose:

- **Google Takeout only** (the default),
- **Every archive**, to open every other zip, tar (also .tar.gz, .tgz, .tar.bz2, .tar.xz) and 7z file too (slower: each is read in full once),
- **Off**.

Folded under "Other folders of archives to open" you can list folders, such as old phone backups, whose archives are always opened.

**Archives are read in place: nothing is extracted to disk.** Each file inside is hashed like a loose file, so it joins the duplicate report, and an archive inside an archive is opened one level deep.

**A zip's files are unzipped only when they can be a copy.** A zip lists every file it holds with its size at the end of the file. A file whose size no other file has (not on disk, not in another archive, not twice in the same zip) can't be a copy of anything yet. So it is listed in the index and counted as "not on disk yet", but it is not unzipped or hashed. Once a file of that size turns up anywhere, the next scan's full-hash step reads just that file from the zip, and it is compared like any other.

- Photos, JSON files and archives inside an archive are always read. A recompressed or re-tagged photo has another size, and the JSON gives photos their dates.
- A zip that holds the same path twice is read whole.
- Tar and 7z files are still read whole: they have no table of contents to read first.
- A file that is listed but not read never counts as a copy, so it can never make an archive removable.

**Each archive is read as few times as possible:**

- It is opened once per scan, even when several of these rules pick it, and not again until its size, date or inode changes. When an archive is opened again for another reason, the scan log says why.
- A big archive's contents are saved as it is read (about once a minute), so a scan stopped in the middle of one carries on from where it stopped. A zip skips straight to the next file; a tar streams past what it already has without hashing it again. Until it is read to the end it counts as unreadable: never 100%, never offered for removal.
- Two archive files with the same bytes (a Takeout downloaded twice, a backup of a backup) are read once. When an archive has the same size as one already read, deedoop compares their BLAKE3 hashes (hashes the exact-copy steps would take anyway, so they are not taken twice; a hardlink needs none) and gives the second the first one's contents, which the scan log notes.
- An archive moved or renamed outside deedoop keeps its contents. A walk that finds an archive gone keeps it in the index until the archive step, and an archive at a new place with the same bytes takes its contents over ("moved here from …" in the scan log) without being read. An archive that is gone and turned up nowhere is dropped at the end of the scan.
- Same bytes is told from the same file on the same disk, the archive's BLAKE3 (a tar's is taken while it is read), or for a zip its quick hash and signature (its central directory, read from the end of the file; zips read before this get one on the next scan, in seconds).
- Two disks never read two copies of one archive at the same time: the second waits for the first and then takes its contents.

**The Archives screen** shows, for every archive and every album in it, how much is already on your disks (byte for byte, or the same photo with other metadata), what exists only in another archive, and what is not on disk yet, with previews.

- The parts of a multi-part Takeout (`takeout-…-001.zip`, `-002.zip`, …) are shown as one.
- Google's JSON sidecars are matched to their photos across parts, including the truncated and `(1)` names Google produces, to give each photo its date taken and GPS.

Copies inside archives never count as reclaimable space, because they can't be removed on their own. Tick "Include copies only inside archives" on the Duplicates screen to see them.

### Duplicati backups

A Duplicati backup is a folder of zips: `dblock` volumes hold the data as blocks of about 100 KB, named by the SHA-256 of their content, and one `dlist` per backup version lists every backed-up file with its path, size, date and the SHA-256 of the whole file. A block is a slice of a file, so it never matches a file on disk, and reading every block as a file of its own wrote rows by the million (about 205 hours for 2 TB of volumes on an index on an array disk). deedoop reads what the backup already says instead, and skips nothing:

- **Each dblock**: only its table of contents (the zip's list of names and sizes, at the end of the file: one seek and about 50 KB). No block is decompressed and no row is written per block. A fixed sample of the block names (4,096 per set, 32 KB) tells how much two backup sets share, within about 2%, and shows a backup folder copied whole.
- **Each dlist**: its file list, streamed with a fixed 1 MB buffer, saved once per file and set. A dlist never changes once written, so each is read once. A file an older version already listed writes nothing.
- **Each dindex**: noted; what it says, the dblocks say too.

Volumes are found by their names (`<prefix>-b….dblock.zip`, `-i….dindex.zip`, `-<date>.dlist.zip`) and confirmed by the `manifest` inside; a zip named like one without a manifest is read as an ordinary archive. The same archive scanner choice applies: Duplicati folders are read with "Every archive" or when listed under "Other folders of archives to open". Encrypted backups (`.aes`) can't be read and are compared as plain files.

The **Backup sets** card on the Archives screen shows, for each set: its versions, volumes and size; how much it shares with each other set (or "copy of" another folder); and from its catalog the files listed twice under other paths, the files another set keeps too, and the files on disk:

- **probably**: a file on disk with the same name, size and date;
- **surely**: a file deedoop read in full anyway (to compare it with another file) has the same SHA-256. While a file is read, deedoop computes SHA-256 alongside BLAKE3 only when a catalog lists a file of that size, and saves it only when a catalog holds it.

The hints are worked out at the end of a scan that read a volume or a catalog, or proved a disk file is in one. When Duplicati removes a volume (compacting) or an old version (retention), the set is read again from the start by the next scan: its tables of contents and catalogs, not its blocks. deedoop never offers to remove a backup volume: that would break the backup.

### Removing archives that are already on disk

The Archives screen shows two percentages for every archive:

- **Exact**: the files that have a byte-for-byte copy on your disks outside any archive (for example the folder you unzipped it into).
- **Exact or similar**: also counts the same photo with other metadata and similar photos (recompressed or resized).

Both are rounded down, so 100% always means every file. Files that exist only in another archive, or not at all, never count.

- An archive at **100% exact** gets a "remove" link, and a card at the top offers to remove every such archive at once.
- One at **100% exact or similar** is offered apart, as "review", because removing it removes the originals of the photos that are on disk only as another version. It can be removed only once every similar photo inside it has been looked at in Review and the copy on disk kept over it. Until then the removal screen names the photo that still needs a look.

The removal screen works the coverage out again from the index, lists each archive with its parts, and says how many of Google's JSON files go with it. They are not counted, because Google adds them to every Takeout; in any other archive a JSON file counts like every other file. A multi-part Takeout is removed with all its parts or not at all.

Removal goes through the [Changes flow](#remove-duplicates-and-apply-plans): it needs "Allow changes", goes to the quarantine by default (undo for 30 days), or is deleted for good when permanent delete is turned on. Archives are never turned into hardlinks.

Just before each archive, deedoop checks that the archive is unchanged since the scan and that every file inside still has a copy on disk at the level you confirmed, each looked at on disk (still a regular file with the size and date of the scan). If one does not, that archive is skipped.

## Browsing and metadata

### Every tab answers at once

The totals on the Dashboard, Setup's disk counts, the Duplicates tabs and Checks (files indexed, reclaimable space, groups, same path on two disks, unreadable files) are saved at the end of each scan, change, undo or regroup, while the index is still in memory, so it takes seconds.

- Pages only show them, with a quiet line saying when they are from ("As of Scan #15, 2026-12-06 11:23"). A click or a restart never sets off a count.
- During a scan they stay at the last finished job until it ends. A stopped change keeps the last totals.
- **Recount totals** in Setup works them out again as a job, for when they look wrong. On millions of files on an array disk it takes several minutes.
- The **Remove** button on the Changes screen always shows the exact count.
- The **In quarantine** tile shows the files your changes moved to the quarantine and their size. Each change, Undo and emptying moves it by the files it touched, reading only that change's journal.
- A Review decision updates the Review counts, the similar-photo numbers and "copies you chose not to keep" by what it covers, at once and without counting again. A new match closeness counts them again as a job.

### Metadata

ExifTool reads date taken, camera, resolution, duration and GPS from photos and videos, headers only.

### File details and thumbnails

Each file in Duplicates and Review has a details page with its metadata, hashes and duplicate groups.

Thumbnails are made on demand, two at a time, and cached in `/config/thumbs`. Videos get one too, from a frame ffmpeg takes from their middle, whatever the format. An AVI, WMV or DivX file the browser cannot play shows that frame and "Can't play in the browser" on its page instead of a broken player.

deedoop has no file browser: the **Files ↗** link in the menu opens Unraid's own file manager in a new tab.

## Organizing and removing files

### Organize files

1. Open the **Organize** tab and pick a share and folder.
2. Narrow the files if you like: name contains, kind, year taken, camera, no date, no GPS, duplicates only.
3. Write a move rule such as `Photos/{year}/{month}/{name}`. Tokens: `{name}`, `{stem}`, `{ext}`, `{year}`, `{month}`, `{day}`, `{date}`, `{camera}`, `{folder}`, `{parent}`, `{share}`; presets are included.

The preview shows where every file would go, with a count per destination folder, and sorts them into:

- will move,
- will copy (a device outside the array),
- renamed because the name is taken (`name (1).jpg`),
- already in place,
- already there with the same content,
- conflicts and skipped.

Dates come from EXIF or the Takeout JSON. Photos without one go to an `Undated` folder, use their modified date, or stay put, as you choose.

Moves are **disk-aware**: a file on disk2 going to another share stays on disk2 (`/mnt/disk2/Backups/…` → `/mnt/disk2/Photos/…`), a rename that copies nothing and fills no other disk. A name already used on any disk of the share counts as taken.

Save a plan to keep the list of moves, check it again later against the index (files that changed since are marked) and export it as CSV. **Nothing is moved** until you [apply a saved plan](#remove-duplicates-and-apply-plans) and confirm.

### Remove duplicates and apply plans

**Turning it on.** Changes are off until you tick **Allow changes** on the Setup screen *and* give the container read-write access to some folders (`/mnt` itself stays read-only; see [Let deedoop change files](install-unraid.md#let-deedoop-change-files)). The header shows which. Only files inside those writable folders are changed: Setup lists them, and the Changes screen shows, before you start, which marked copies would be skipped and why (with more than 5,000 marks, the removal checks as it goes and lists what it skipped).

**Marking copies.**

- In **Duplicates**, pick the copy to keep in each group (the suggested one is preselected).
- Or mark every group shown by your filters at once, keeping the suggested, oldest, newest or shortest-path copy, or the one whose path contains some text.
- For a file you want no copy of at all (an old podcast stored twice), **Mark all for removal** marks every copy in its group; **Remove both** does the same for a pair in Review. The Changes screen then warns that no copy will be kept.
- "Keep left / right" decisions from **Review** are added with one click.

Everything you mark lands on the **Changes** screen, with the kept copy (or "no copy kept") shown under each file. Nothing happens until you confirm there.

**Three ways to remove:**

- **Quarantine** (the default): the file is renamed into a hidden `.deedoop-quarantine` folder inside the same share folder on the same disk (or at the top of the writable folder when only a subfolder is writable). It is instant, copies nothing and creates no Unraid share.
- **Replace with a hardlink** to the kept copy, for exact copies on the same disk.
- **Delete permanently**: opt-in, and asks you to type DELETE.

**Checks before every file.** Just before touching each file, deedoop checks it again: unchanged since the scan (size and date), the kept copy still there, unchanged and not the same file. Anything that fails a check is skipped with the reason. A file that was hashed by the scan and has not changed since is trusted, so moving a 3 GB video to the quarantine is an instant rename. Emptying the quarantine (by hand or after 30 days) checks the kept copy the same way, at its old place or where Organize moved it.

**Paranoid mode** (Setup, off by default) also reads both copies again before a delete, a hardlink or emptying the quarantine: exact copies are hashed, "same photo, other metadata" images compared, "same recording" streams hashed, and the status shows how much has been read.

A quarantined file whose kept copy fails a check is **kept back**: it stays in the quarantine with the reason, the change is not emptied automatically, and **Undo** puts it back.

**Applying a plan.** A saved [Organize](#organize-files) plan is applied from its page: files on the same disk are renamed, files from another device are copied, verified and the original goes to quarantine, and a destination that became taken is skipped.

**Undo and the quarantine.** Every change is journaled:

- **Undo** puts every file of a change back. It is on each row of the Changes History and on the change's page.
- **Restore selected** on a change's page puts back only the files you tick (up to 200 at a time, one page of the list); the rest stay in the quarantine.
- deedoop runs one job at a time: an Undo or restore started during a scan waits for it, and the page says which job it waits for.
- **Empty quarantine** deletes them for good.
- Quarantined files are deleted automatically after 30 days (configurable, or never).
- The quarantine is never scanned.

## Access and security

### Sign-in and read-only mode

One admin account. Signed out, deedoop never changes anything: every change (files, marks, review decisions, plans, settings, scans) needs the signed-in admin.

- An admin switch decides what signed-out visitors see: just the scan status and the sign-in form (the default), or every page read-only.
- On first start, the admin is created with a one-time **setup code** from the container log, so nobody else on your network can claim it.
- Passwords are hashed with Argon2id. Sessions are cookies that expire after 8 hours idle or 7 days.
- Five wrong passwords lock that address for 15 minutes (doubling each time), without locking you out from your other devices.
- Turning on changes or permanent delete, permanent delete and emptying the quarantine ask for the password again after 10 minutes.
- Setup shows a security log of sign-ins and changes.

See [SECURITY.md](../SECURITY.md).

### Built-in HTTPS

Off by default. Set `DEEDOOP_HTTPS=on` and deedoop serves HTTPS on its usual port:

- with your certificate, if you put `cert.pem` and `key.pem` in the `tls` folder of its appdata,
- otherwise with a self-signed certificate it makes on first start (browsers warn once per device; the Setup screen shows the fingerprint to check).

A certificate that cannot be used falls back to the self-signed one, and Setup says why. TLS 1.2 and 1.3 only. For access from outside your home, a reverse proxy with a real certificate is still the better choice.

## Look

### Light and dark themes

Follows your system setting, or pick Light or Dark in the header; the choice is remembered per browser.
