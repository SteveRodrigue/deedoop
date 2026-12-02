---
bump: minor
---
deedoop now waits while Unraid checks or rebuilds parity, so the two don't slow each other down.

### Added

- While Unraid runs a parity check, parity sync, data rebuild or disk clear, a running scan or change pauses and carries on by itself when it ends; a job started meanwhile waits in the queue. The status bar and the Dashboard say what the job waits for and how far Unraid is, and **Run anyway** lets it share the disks this time. When Unraid pauses its own check (its Pause button or the Parity Check Tuning plugin), deedoop carries on.
- The benchmark only runs during normal Unraid operation: it can't be started while a parity check, sync, rebuild or clear runs (its numbers would include Unraid's reads), and one that is running stops when such an operation starts, with a line in the scan log.
- Setup has an **Unraid parity checks** card to turn the waiting off; it also says whether deedoop can see Unraid's array status.
- The Unraid template mounts **Unraid array status** (`/var/local/emhttp`, read-only), where deedoop reads the four `mdResync…` fields of `var.ini` and nothing else. An existing container needs this path added by hand; see the install guide, Parity checks. Without it deedoop never waits, and the Dashboard and Setup warn that a scan during a parity check can make both very slow and the pages unresponsive, with the steps to add it.
