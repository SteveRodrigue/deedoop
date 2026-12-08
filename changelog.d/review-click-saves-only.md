---
bump: patch
---
Keep, "Images are different" and the other Review choices answer at once on a big library.

### Fixed

- A Review choice on similar photos, songs or videos took minutes on a large index: each click rebuilt the similar groups around the pair, and similar photos chain into sets of tens of thousands. A click now saves the choice and the Review counts only (one click: 6 minutes to half a second on a 2-million-file test index on a slow disk).

### Changed

- The similar groups on the Duplicates tab, and their "to review" counts, catch up with your Review choices at the next scan or change. Marks and removals read your choices directly, as before.
