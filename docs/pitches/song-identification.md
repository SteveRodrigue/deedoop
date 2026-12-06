# Pitch: find other versions of the same song

Status: part 1 (offline wider matching) shipped in December 2026: any length,
any start in the first two minutes, labelled "Other version" in Review. Parts 2
to 4 (online, opt-in) are still ideas, listed in [ROADMAP.md](../../ROADMAP.md).

## The problem

deedoop is about getting disk space back, and music collections hide a lot of
it in songs that are *almost* the same: the album track and the best-of copy,
a remaster, the radio edit, a rip with two extra seconds of silence, a copy cut
from a longer mix. They are different bytes and different encodes, so exact and
"same recording, other tags" matching miss them.

Milestone 8 already catches part of this: it fingerprints the first two minutes
of every song (Chromaprint) and pairs re-encoded copies in Review. But it only
compares songs whose lengths are within 3 seconds and whose openings line up
within about 5 seconds, so most versions above slip through. It also can't say
*what* a song is, so untagged files (`Track 07.mp3`) can't be matched by name
either.

## What you get

The priority is space; naming is how we get there.

1. **More near-duplicate songs found, offline.** Wider matching on the
   fingerprints deedoop already has: longer offsets (leading silence, a
   different intro), a length gap scaled to the song instead of a fixed 3
   seconds, and matching a short song against part of a longer file. These go
   to the existing **Songs and videos** Review queue, with the space removing
   the weaker copy would save.
2. **Same song, other release (online, opt-in).** Each song's fingerprint is
   looked up on [AcoustID](https://acoustid.org), which returns its
   [MusicBrainz](https://musicbrainz.org) recording. Files with the same
   recording are the same performance even when their fingerprints differ
   (album versus compilation, a remaster, a different rip), and become Review
   suggestions too. The keeper rule stays: lossless first, then bitrate, then
   the more complete tags.
3. **A space total for it.** Review shows how much these suggestions could
   free; like other fuzzy matches it is not counted as reclaimable until you
   decide.
4. **Names as a bonus.** The found title, artist and album show on the file
   page and let the Music view in Browse group untagged songs with their tagged
   copies, which makes the remaining copies easy to spot by eye.

Out of scope for the first version: live versus studio and covers (different
recordings, rarely what you want removed), and writing tags into files (a file
write, so a later step through the Changes screen and `safepath`).

## How

- **Reuse the fingerprints.** No new listening for part 1 or 2: the raw
  Chromaprint stored by M8 is used as is for wider matching, and turned into
  AcoustID's compressed form for lookups (a small pure-Python encoder).
- **Background lookups.** A job after the fingerprint step sends the
  fingerprint and length to AcoustID's lookup API (`meta=recordings
  releasegroups`), which already returns the recording and names, so
  MusicBrainz itself is rarely called. It keeps to AcoustID's 3 requests a
  second: 20,000 songs take about two hours on the first run, and only new
  songs after that.
- **Cached in the index.** Results (or "no match") are stored against the
  fingerprint, like Review decisions, so renames, moves and rescans never ask
  again.
- **Opt-in and offline-first.** Part 1 needs no network and could ship first.
  Part 2 sits behind a **Look up songs online** switch on the audio scanner's
  Setup card, off by default, with a plain note on what leaves the server. A
  failed or slow lookup just leaves the song unmatched and is retried later.
- **Privacy and security.** Only the fingerprint and the length are sent: no
  file names, paths or tags. This would be deedoop's first outbound
  connection, so: fixed HTTPS hosts only, stdlib `urllib` (no new dependency),
  short timeouts, response size caps, results validated at the edge (SC7) and
  escaped in templates (SC6), with tests for each.
- **API key.** AcoustID lookups need a free application key: a project key
  with a setting to use your own.

## Open questions

1. ~~Ship part 1 (offline wider matching) on its own first?~~ Yes (Steve, 2026-12-06).
2. How loose may the offline matching get before Review fills with false
   pairs? This needs testing on a real collection.
3. ~~Should "same recording, different master" pair automatically, or only when
   lengths are close too?~~ Any length, labelled "Other version" in Review
   (Steve, 2026-12-06).
4. Ship a project AcoustID key, or ask each user to register one? A project key
   has to be registered under a public name, which touches the no-publishing
   rule.

## Rough size

Part 1 is a small patch-sized change to `media_similar.py` plus tuning on real
data. Part 2 is a milestone about the size of M8's audio half: lookup job with
a rate limiter and cache table, the fingerprint encoder, the Setup switch,
Review and file page changes, and security tests for the outbound connection.
