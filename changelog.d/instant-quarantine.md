---
bump: patch
---
Moving duplicates to the quarantine is instant again: big files are no longer read twice before the move.

### Changed

- A move to the quarantine no longer reads both copies again first (about 6 GB per pair of 3 GB videos, a minute or more each). It is a rename on the same disk. Both copies are read again when the quarantine is emptied, by hand or after 30 days, before anything is deleted for good.
- A quarantined file whose kept copy no longer matches when the quarantine is emptied (changed, moved away or deleted) is kept back with the reason, marked **kept back** on the Changes screen; the change is no longer emptied automatically and **Undo** puts the file back.
- While two copies are read again (delete, hardlink, emptying the quarantine), the change's status shows how much has been read, and emptying the quarantine shows its progress.
