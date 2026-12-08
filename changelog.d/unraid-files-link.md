---
bump: patch
---
A **Files ↗** link in the menu opens Unraid's own file manager, where the Browse tab used to be.

### Added

- **Files ↗** in the menu opens Unraid's file manager (Shares, `/mnt/user`) in a new tab. It uses the server you opened deedoop on, with http on port 80. If your Unraid web UI uses https or another port, set `DEEDOOP_UNRAID_URL` ("Unraid web UI" in the template's advanced settings).
