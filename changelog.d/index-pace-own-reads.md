---
bump: patch
---
Scans no longer crawl for hours while looking through the index or walking a big folder when the index sits behind /mnt/user.

### Fixed

- With the index behind /mnt/user (Unraid's default), Unraid's share layer reads the disk for deedoop, so deedoop's careful index pacing took its own reads for another program's. It stepped aside from itself every few seconds, and steps that read a lot of the index ("Quick hashing same-size files: still looking through the index", walking a share's top folder) took hours. It now counts those reads as its own. It still steps aside for real other programs and keeps to the busy target.
- A disk thread no longer pays twice for the files it reads: once from its disk's pace and again from the index's when it saves the hashes.
- The job log now says when index work is slowed down to stay gentle, and why. A folder being walked is called a folder, not "this file".
