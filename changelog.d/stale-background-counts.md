---
bump: patch
---
Page numbers refresh again during a long scan instead of saying "Numbers below are from" a time hours ago.

### Fixed

- While a scan ran, a page count that took a different time than the one before was outdated the moment it finished, so the counts started over and over, one at a time, and the "Updating in the background" line could show numbers hours old. A finished count now stays put for two minutes, or four times as long as it took.

### Changed

- The "Updating in the background" line says when the count now running started, or that it waits for another count, and how long the last one took. Counts that take 30 seconds or more are noted in the container log.
