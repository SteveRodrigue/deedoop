---
bump: minor
---
Nothing counts in the background any more: Review decisions and marks update their own numbers at once, so no page says "being worked out".

### Changed

- Review's counts, the "copies you chose not to keep in Review" line on the Changes screen and the similar-photo numbers on the Dashboard and Duplicates now follow each decision at once, without counting again. They are saved by the jobs like the other page totals; a new match closeness counts them again as a job.
- The marked total (Duplicates, Changes) is read from the marks alone: each mark keeps its file's size. On a cold array disk it took a minute for 20,000 marks, and with no marks at all SQLite read every file.
- Finding the copies you chose not to keep in Review starts from your decisions instead of every similar pair: about ten minutes on a cold two-million-file index before, seconds now.

### Removed

- The background counting behind the pages, and its "newer ones are being worked out" line. An uncounted number shows "–".
