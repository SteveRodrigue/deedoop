---
bump: patch
---
Two ways to lose every copy of a file are closed: a change waiting in the queue now keeps the copy it counts on, and an archive with files inside that were never compared is no longer shown as fully on disk.

### Fixed

- A removal waiting in the queue (behind a scan, say) did not protect the copy it keeps. A second removal queued after it, with "Mark all for removal" or Review's "Remove both", could remove that copy too, leaving none. Now such copies stay marked, with the reason, until the first change has run, and each removal checks the other waiting changes again just before it touches a file. An archive removal no longer counts on a loose copy that another waiting change will remove (#64).
- An archive holding the same path twice (an appended tar keeps each newer version after the older one) or a name the index cannot hold could show as "100% exact" and be offered for removal, though a file inside was compared with nothing. Such files now count as not on disk, the removal is skipped with the reason, and the Archives tab counts them as new. Zips indexed by an earlier version have their list of files checked just before removal; tar and 7z archives indexed by an earlier version are read once more by the next scan (#65).
