---
bump: minor
---
Jellyfin, Plex and your other containers stay responsive while deedoop scans: it waits while another app reads a disk, leaves them the CPU and stops pushing their files out of memory.

### Added

- Setup > Disk mode > Sharing the server: **Step aside while another app reads a disk** (on by default with Gentle's busy target). While another program reads a disk deedoop is scanning (Jellyfin playing a film, Plex loading posters), deedoop stops reading that disk until it has been free for 15 seconds; its other disks keep their pace, and Stop and Pause still work. deedoop tells the other program's reads from its own with the kernel's counters, and the scan log says when it steps aside.
- Setup suggests `--cpu-shares=256` when the container still has Docker's default CPU share, which is the same as every other container's whatever deedoop's priority. The Unraid template and the Compose example now set it; a container you already created needs it added to Extra Parameters by hand.

### Changed

- Gentle scans run ffmpeg with one decoding thread instead of one per core, so a transcode keeps the cores.
- Every file a scan reads, small photos and archives included, is dropped from the memory cache afterwards, so other containers' cached files (posters, databases) stay in RAM.
