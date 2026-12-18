---
bump: minor
---
Quarantined files are easier to get back: Undo sits on each change in the History list, and you can restore only the files you tick.

### Added

- **Restore selected** on a change's page: tick files (or "All on this page") and only those go back where they were; the rest stay in the quarantine. Up to 200 at a time, one page of the list.
- An **Undo** button and a **Pick files** link on each row of the Changes History, so a change no longer has to be opened to be undone.

### Changed

- When another job is running, starting an Undo or a restore says it is queued and starts when that job finishes (for example "starts when Scan #32 finishes"), and the change's page says it is waiting. Jobs still run one at a time.
- "Undo this change" is now "Undo the whole change".
