---
bump: patch
---
The image now runs Python 3.14 instead of 3.12. Nothing changes on screen.

### Changed

- The image is built on Python 3.14. Its standard library reads zstd itself, so
  the `backports-zstd` package is no longer installed.
