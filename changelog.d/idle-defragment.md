---
bump: patch
---
When nothing runs, deedoop puts the index's pages back in order once they have come apart, so pages read the disk in one go instead of seeking for every page.

### Changed

- The quiet-time compaction now also checks how scattered the index is (the share of pages of the big tables that follow each other in the file, from a small sample). Below half, it rewrites the index in order with a full VACUUM, under the same rules as before: only after 10 quiet minutes, at idle disk priority, with enough free space next to the index, and any job or saved form stops it. On a 2M-file index on a slow disk, reading the files per disk went from 86 s to 2.8 s and the photo details from 55 s to 1.8 s.
