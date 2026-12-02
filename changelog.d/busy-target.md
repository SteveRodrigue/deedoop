---
bump: minor
---
Gentle scans now keep each disk about 50% busy instead of reading it at a fixed 40 MB/s, and the benchmark can propose reading every disk at once at that pace.

### Added

- Setup > Disk mode > Sharing the server: Gentle holds each disk back by **how busy it is** (default about 50% busy, the Busy column of the header's monitor) or by **a fixed speed** in MB/s. With the busy target, deedoop reads faster while a disk is quiet and slows down on its own while another container, a parity update or the index keeps that disk busier. Each file opened counts as a seek, so disks full of small photos slow down too.
- The scan log says, per disk, whether it is kept at the busy target or read at the fixed cap (when this container cannot see the drive's busy time).

### Changed

- With the busy target, the benchmark proposes as many disks at once as fit at that pace, within 80% of the most your controller delivered and of what the CPU hashes, instead of 2 at most. Run the benchmark again to get the new proposal; results saved before keep proposing 2.
- ffmpeg's media stream hash and the ExifTool, ffprobe and fingerprint reads now count toward a gentle scan's limit per disk.
