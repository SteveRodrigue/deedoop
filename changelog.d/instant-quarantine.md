---
bump: minor
---
Moving duplicates to the quarantine is instant again: big files are no longer read twice before the move.

### Added

- **Paranoid mode** in Setup, Changes (off by default): reads both copies again before a delete, a hardlink or emptying the quarantine, and shows how much has been read.

### Changed

- A file the scan hashed and that has not changed since (size and date) is trusted: moving it to the quarantine is a rename on the same disk and reads nothing (it used to read both copies, about 6 GB per pair of 3 GB videos). Deletes and hardlinks no longer read both copies either, unless paranoid mode is on.
- Before the quarantine is emptied, the kept copy is checked again (still there and unchanged, or moved by Organize). A quarantined file whose kept copy fails that check is kept back with the reason, marked **kept back** on the Changes screen; the change is no longer emptied automatically and **Undo** puts the file back.
- Emptying the quarantine shows its progress on the status bar.
