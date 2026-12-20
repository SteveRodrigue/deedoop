# Scan stages and slots

How to read the scan card's stage table, and why some disks are further
along than others.

![The scan card: one row per disk, one column per stage, one stage's explanation open](images/scan-stages-dark.png)

## The stage table

A scan reads each disk through a list of **stages**. The table has one row per
disk and one column per stage, in the order a disk goes through them.

| Stage | What it does | Turned on or off in Setup |
| --- | --- | --- |
| Walk | Lists every file and folder on the disk, and notes what is new, changed or gone since the last scan. | Always runs |
| Photos | Reads each photo and hashes only the picture, so copies that differ only in their EXIF tags still match. | Photos scanner |
| Photo prints | Makes a small visual fingerprint of each photo, to find resized or recompressed copies. | Similar photos, on the Photos scanner |
| Media info | Reads video and audio headers (length, codecs, streams) with ffprobe. Nothing is decoded. | Videos and Music scanners |
| Archives | Looks inside zip, tar and 7z files and hashes each file in them, without extracting anything. | Archive scanner |
| Takeout JSON | Reads Google Takeout's .json files and pairs them with their photos. | Archive scanner |
| Metadata | Reads dates, cameras and tags with ExifTool, for Organize and the file pages. | Read dates, cameras and GPS |
| Quick hash | Hashes a few blocks of each file that has the same size as a file on any disk. | Always runs |
| Full hash | Reads whole files whose quick hash matched another file, to prove they are exact copies. | Always runs |
| Streams | Hashes the audio and video streams, so the same recording with other tags matches. | Videos and Music scanners |
| Video prints | Makes a 12-frame fingerprint of each video, to find re-encoded copies. | Re-encoded songs and videos |
| Song prints | Makes an audio fingerprint of each song, to find re-encoded copies and other versions. | Re-encoded songs and videos |
| Group | Builds the duplicate groups and similar pairs from every disk. | Always runs |

Only the stages your settings use are shown. A cell says:

- **✓ and a time**: the disk finished that stage, in that time.
- **a bar and a %**: the disk is working on it now (*catch-up* when it is a
  short second pass, see below).
- **—**: nothing to read: the disk has nothing of that kind (no archives, no videos), or nothing new since the last scan.
- **·**: not started yet.
- **ready** (Group column): the disk is through every other stage.

Under the table, **Working now** has the details of each disk at work: its
file, speed and time left for the stage.

## Why disks are at different stages

Disks don't wait for each other. As soon as a disk finishes a stage, it goes
on to its next one. A disk with few files, or no archives, can finish all its
stages while another disk is still in Archives. Only **Group** waits, because
it compares every disk's files.

Quick hash, Full hash and Streams compare files across disks (*all disks*
under their names). A disk runs them with what the index knows at that time.
When another disk later adds files that could match (it walks, opens
archives, reads photos or media headers), disks that already ran those stages
get a short **catch-up** for the new matches only.

## How disks share the slots

**Disk mode** in Setup sets how many disks are read at once: one in single
mode, or the number of *slots* in parallel mode. The queue follows three
rules:

1. **A disk never runs two stages at once**, so its drive head is not pulled
   two ways.
2. **When a slot frees up**, it goes to a disk that has stages left and
   nothing running.
3. **The earliest stage wins.** Of those disks, the one whose next stage comes
   first in the list goes next; on a tie, the first disk.

The picture below runs the real queue (`engine.run_queue`) with 3 slots and
4 disks, using example stage times shaped like a first scan where disk1 and
disk4 hold hundreds of GB of backup archives.

![The job queue simulated: 3 slots, 4 disks, the first 60 hours](images/scan-slots.png)

What it shows:

- **All 3 slots stay busy** until about hour 52. Hatched areas are a disk that
  had stages left but found every slot taken.
- **Earliest stage wins** makes disk1 and disk4 start their long Archives
  early. From then on they hold 2 slots, and disk2 and disk3 take turns in the
  third.
- **After hour 52**, disk2 and disk3 have nothing left, and disk1 and disk4
  can't take a second job (rule 1). The third slot stays idle, and the table
  shows disk2 and disk3 as *ready* for Group.
- **The scan ends when the longest disk ends**, whatever order the queue
  uses. More slots help only while more disks have work left.

To draw it again (after changing the queue): `python scripts/slot_timeline.py`.
