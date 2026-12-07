---
bump: patch
---
After a change, the archives' coverage is updated from the archive files that share content with what changed, instead of rechecking every file of every such archive.

### Changed

- A change or its Undo reads the status of the archive members that share content with the changed files (the same bytes, the same photo or a similar photo) before and after, and moves each archive's coverage counts by the difference. It used to work out every member of every archive that shares anything with them again: 3 minutes for 25 archives after a change on a 1.9M-file index. An archive that is itself removed or put back is still worked out whole.
