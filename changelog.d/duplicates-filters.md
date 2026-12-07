---
bump: patch
---
After a change or an Undo the page totals move by what changed instead of being counted again, and searching or filtering Duplicates, the Changes list and song or video decisions no longer read the whole index.

### Changed

- A change or its Undo no longer counts the Dashboard numbers, files per disk, Duplicates tabs, Checks and Review counts again over the whole index: it reads the files and groups it touched before and after and moves the saved totals by the difference. On a 2M-file index on a slow disk this step went from about 15 minutes to about 11 seconds. Browse's filter lists stay as they are (the copy you keep has the same dates and cameras).
- Duplicates search and the disk filter read the matching files once instead of checking every group one by one: on a 2M-file index on a slow array disk a search went from about 4 minutes to about 30 seconds the first time, under a second after that.
- Duplicates filtered by kind (photos, videos, music...) take their count from the totals saved by the last scan. Other filters count up to 1,000 groups and show "1,000+" and "at least" beyond that, with Next pages still working.
- The Changes list is sorted with a new index on mark size instead of joining every mark to sort it.
- Deciding or undoing a re-encoded song or video pair rebuilds only the groups around that pair, not every song and video group (was 7 minutes cold on a big index).
