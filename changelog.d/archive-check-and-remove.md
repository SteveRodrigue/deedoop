---
bump: patch
---
The "exact or similar" archive button opens at once and says what it does.

### Changed

- Archives: the "Review…" button for archives at 100% exact or similar is now "Check and remove…", and the screen
  says that a similar photo counts only once you keep the copy on disk in Review. Each archive links to its similar
  photos.

### Fixed

- Opening that screen (and pressing Remove on it) read every file inside every Takeout part again first, which took
  minutes on an array disk. It now lists them from the saved counts. The removal job checks the similar photos in the
  background, and a Takeout with a similar photo nobody chose stays whole: none of its parts is removed.
