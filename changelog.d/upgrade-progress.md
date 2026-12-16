---
bump: patch
---
The "getting its database ready" page now shows what a long upgrade is doing.

### Added

- The page names the part of the step that's running and how long it has been going (for example "Building index 3 of 6"). It also shows how much the upgrade has read and written, how long it has paused to stay gentle on the server, whether it is waiting for the server to calm down, and its last eight log lines. Everything comes from memory: drawing the page reads nothing from the index.

### Fixed

- An upgrade that stopped after copying the similar-photo pairs no longer reads the whole list of files inside archives again (about 8 million rows on a big index) before it goes on.
