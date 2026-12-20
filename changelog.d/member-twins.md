---
bump: patch
---
A big file on disk that is also inside an archive is found again: the Archives screen no longer calls it "not on disk yet".

### Fixed

- A file over 128 KB that is on disk and inside an archive, with no other copy on disk, never had its full hash taken (since files inside archives stopped keeping a quick hash), so videos, documents and other big files inside Takeouts and zips showed as not on disk, and their archive never reached 100%. The full-hash step now also reads such files. The next scan checks each disk's big files once for this (reading only the ones that match a file inside an archive by size); later scans look only from new files and new archives.
