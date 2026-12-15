---
bump: patch
---
"Finding similar photos" saves its pairs with fewer scattered writes, and its progress no longer shows 99.9% "finishing" while it is still saving.

### Fixed

- After comparing the photos, "Finding similar photos" showed "99.9% · 1,263,678 of 1,263,678 files · finishing" for hours and the log said "no progress", while it was still saving the pairs it had found. The count is now in photos and only moves when a range of photos is compared and saved, and a line under it says what it is doing ("comparing photos 1 to 369,266: round 120 of 548", "saving the pairs of photos …: 120,000 of 583,711 pairs").
- Each new pair's Review sort details (size, name, folder, date) are written with the pair instead of in a second pass that rewrote every new pair and four indexes again, scattered over an array disk.
- The job log gets a line for each range of photos that took a minute or more, with how long comparing, waiting for the index and writing to disk took, and a summary at the end, so a slow step shows where its time goes.
