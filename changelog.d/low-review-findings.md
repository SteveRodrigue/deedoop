---
bump: patch
---
Small fixes from the code review: safer moves, a tidier index and scan log, and a quieter security log.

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
