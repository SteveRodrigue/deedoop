---
bump: patch
---
A change that a restart stopped no longer sits "queued" forever with nothing running.

### Fixed

- A change could stay "queued" for good with nothing running and no way to
  start, undo or empty it. A restart had stopped its job before the change
  touched its first file, and Dismiss on the Dashboard closed only the job.
  Dismiss now closes the change too, and deedoop closes any change whose job
  has ended when it starts and after each job, so a stuck one from before
  this fix shows as stopped after the update.
- A change waiting for Resume after a restart now reads "interrupted" on the
  Changes pages, with a link to Resume or Dismiss it on the Dashboard, instead
  of "queued".
