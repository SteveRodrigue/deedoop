# deedoop: notes for Claude and other AI agents

deedoop is a duplicate finder for Unraid (Python 3.14 in the image, code kept 3.12-compatible; FastAPI + Jinja + htmx,
SQLite). It can move and delete files on someone's array, so security rules
are not optional.

## Safe first: never endanger the host or the data (2026-12-08)

deedoop shares a home server with everything else on it. Being safe and secure
comes before feeling fast. Found live: 0.42's "Index in RAM" copied the index into
the container's /tmp at startup and brought a 12 GB Unraid server down.

- Bounded resources. RAM, CPU, disk I/O and disk space each have a fixed,
  stated limit that does not grow with the size of the index or the library.
  Never put the index, a copy of it or a temporary file the size of the index in
  RAM (`/tmp` is a tmpfs on Unraid).
- Nothing heavy at startup. Starting the container opens the index and
  serves pages. Upgrades are the one exception: batched, resumable, and with
  their cost stated in the PR.
- Background work is fine when it is bounded, paced (`pace.py`), stoppable, and
  stays out of the way of other containers.
- No tricks to make deedoop look faster: no copies of the index, no full-index
  rewrites to reorder pages, and no new modes the user has to configure by hand.
  Speed comes from queries that read less, and from totals saved by jobs.
- Don't replace or copy what Unraid already does (2026-12-08): its
  dashboard, file manager, Docker logs, scheduler, notifications, disk health and
  reverse proxies. Use them or link to them. deedoop does duplicates and what
  only an index of file contents can do.
- Every PR that adds work says its worst-case cost (memory, CPU, I/O, disk
  space, time) on the reference setup: about 2M files, a 1 GB index on an array disk,
  12 GB RAM, no cache pool.

## Gentle on the server, always (2026-12-16)

The 0.46.0 upgrade copied 7 GB of the index at full speed and a user's whole
server stopped answering. "Make sure the coding guidelines, the design and the
way we handle this project always proposes solutions that won't starve the
server or mitigate in case it could happen (like our gentle scanning options)."

- Every heavy task is paced like a scan, not only scans: upgrades, the
  compactor, rebuilds, regroups, totals. `db.connect` connections are paced by
  `deedoop/indexpace.py` (busy target, step aside, writes paid as made). Never
  open the index another way, pass `paced=False` (web pages' pool only) or
  replace a connection's progress handler; `tests/test_indexpace.py` guards it.
- Pacing counts read/write calls, not only the disk's own counters: through
  /mnt/user (FUSE) the share layer does the disk I/O and a thread's storage
  counters stay at 0 (0.47.0 ran unpaced there). Index work also waits while the
  whole server is strained (`indexpace.wait_for_calm`, kernel PSI); call it before
  any step SQLite cannot pause. Test pacing as the reference setup runs it: /config via /mnt/user.
- Never `DROP` a big table or index to free space: set it aside unused
  (`db._set_old_pairs_aside`). The 0.46.0 pairs drop ran 12+ hours unpaced.
- No big step SQLite cannot pause: a `DROP` of a big table or index, a full
  `VACUUM`, one-transaction `CREATE INDEX` over millions of rows, a huge WAL
  checkpoint. Split them and state the largest one.
- Upgrades: lowest CPU and disk priority, batched, resumable from any point.
- Every plan and PR states how its heavy work is paced and its worst-case load
  on the reference setup (2M files + 8M archive members, 13 GB index on an array
  disk, no cache pool, 12 GB RAM). A plan that cannot be paced needs the
  maintainer's approval first.

## Frugal with the database (2026-12-08)

The index is about 1 GB of SQLite on a spinning array disk, with no SSD and no
cache pool: every page SQLite reads cold costs a seek, and every write also
updates parity. Each read and write must earn its keep.

- Read only what the screen or the job needs. Never recount, regroup or rebuild
  what did not change: work out the part a change touched, or adjust a saved
  total by what moved.
- Write only what changed, in batches. No rewriting rows that are already right,
  no per-click or per-file commits where a batch will do, no saving a value on
  every poll.
- Polls and refreshes read nothing from the index unless the answer can have
  changed since the last one, and stop when nothing runs or the tab is hidden.
- Every PR that adds repeated work (per poll, per page, per click, per scan) says
  how often it runs and roughly how many rows it reads and writes each time.

## Always

- Follow the secure coding rules in [docs/secure-coding.md](docs/secure-coding.md)
  (SC1 to SC10) and cite the rule id in comments where it explains a choice.
- Run `make check` while working and `make ci` before every push. Both must pass.
- New state-changing routes are `POST`; the guard in `deedoop/web/security.py`
  covers them. Add `{% include "_csrf.html" %}` to every `<form method="post">`.
- File changes on `/mnt` only through `deedoop/safepath.py`.
- Archives are never extracted; use `deedoop/limits.py` budgets.
- SQL uses `?` placeholders for every value.
- No inline `<script>` or `on…=` attributes in templates; put behaviour in
  `static/app.js`.
- Every security fix ships with a test that fails without it.
- Every screen works in light and dark themes and on a phone.
- Any PR that changes how the UI looks refreshes the affected screenshots
  (README, `docs/images`): run `python scripts/screenshots.py` and say so in the PR.
- Never edit the version (`pyproject.toml`, `deedoop/__init__.py`) or the top of
  `CHANGELOG.md` in a PR: parallel PRs conflicted there. Every PR that changes
  behaviour or the image adds one fragment, `changelog.d/<change>.md`, with
  `bump: minor` (new feature set) or `bump: patch` (fix, small improvement) and
  Keep a Changelog sections (Added, Changed, Fixed, Removed, Security); see
  `changelog.d/README.md`. On merge, CI (`scripts/release.py`) sets the version,
  writes the CHANGELOG entry with the PR number, and builds the image, so the
  footer shows which build is running. Plans and ideas go in `ROADMAP.md`; move
  them to a fragment when they ship. Keep the README short: feature details go in `docs/features.md`,
  settings in `docs/configuration.md`, dev notes in `docs/development.md`.
- Brand: Ledger palette and the deedoop logo (second e and o in the greyed `--copy` tone).
  Design explorations live in `branding/`, which is gitignored: keep design work there.

## Never

- Rebuild a feature Unraid already has (link to it instead).
- Keep the index, a copy of it, or temporary files the size of the index in RAM,
  or run heavy work when the container starts (see "Safe first" above).
- Run heavy work on the index unpaced, or in one step SQLite cannot pause (see
  "Gentle on the server, always" above).
- Recount, regroup, rebuild or rewrite what did not change (see "Frugal with the
  database" above).
- Weaken, skip or delete a security test, or add `# noqa` to a security rule
  without a reason on the same line, to make a build pass.
- Add a dependency without `make lock` and a reason in the PR.
- Log or display passwords, session tokens or setup codes.
- Commit `.local-exiftool`, `.ca-local.crt` or other local-only CI files.

## Layout

- `deedoop/web/app.py` routes; `deedoop/web/security.py` guard and headers;
  `deedoop/auth.py` accounts, sessions, throttling.
- `deedoop/changes.py` removals and moves (M6); `deedoop/safepath.py` the only
  filesystem writes.
- `deedoop/archives.py` + `deedoop/limits.py` archive reading.
- `deedoop/backups.py` Duplicati backup sets: read through their catalogs and block names, never a row per block.
- `deedoop/metadata.py` ExifTool and `deedoop/av.py` ffprobe/ffmpeg (the only subprocesses).
- `deedoop/media_similar.py` re-encoded songs and videos (M8): fingerprints,
  pairs, review decisions.
- `deedoop/tls.py` built-in HTTPS (your certificate or a self-signed one);
  `deedoop/control.py` progress, ETA and the scan log lines.
- `deedoop/indexpace.py` paces every work connection's index I/O (busy target, step aside);
  `deedoop/compact.py` gives free pages back a little at a time.
- `deedoop/heartbeat.py` progress lines and heartbeats in a running job's log. A new long
  step reports through `status.set(step=, done=, todo=, unit=)` so it is never silent.
- `deedoop/totals.py` page totals: saved at the end of the jobs that change them (a change or Undo moves them by what it touched: ChangeTotals),
  adjusted by Review decisions, only read by pages. Pages never run a slow query
  inline and nothing counts in the background. `deedoop/summaries.py` is left for
  previews that depend on what was asked (Organize, which marks would be skipped).
- `deedoop/scanners.py` the scanner registry: photo, video, audio and archive
  analysis are plugins an admin can turn off. A new kind of analysis is a new
  `Scanner` row with hooks, never an `if` in the engine.
- `tests/test_security.py` the security tests, named by rule and finding.
