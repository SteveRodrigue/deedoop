---
bump: minor
---
Zips are read faster: a file inside whose size nothing else has is listed, not unzipped, until a file of that size turns up.

### Changed

- A file inside a zip whose size no other file has (on disk, in another archive, or in the same zip) is listed from the zip's table of contents and counted as not on disk yet. It is not unzipped or hashed. When a file of that size turns up, the full-hash step reads just that file from the zip. Photos, JSON files and archives inside archives are always read. This saves the unzip and one hash row per such file. Tar and 7z files are still read whole.
