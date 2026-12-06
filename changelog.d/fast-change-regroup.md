---
bump: patch
---
A change (removing or moving files) no longer sits for hours in "Building duplicate groups" on a big index.

### Fixed

- After a change, "Building duplicate groups" looked for archives holding the same content by walking every hash in the index once for each batch of 500 changed files (hours on about 2 million files on an array disk), and kept the disk too busy for the page counts to finish. It now looks up only the changed files: seconds instead of hours.
- A review decision in a big group of similar photos no longer reads every similar group to rebuild it.
