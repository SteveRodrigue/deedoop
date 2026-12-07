# Development

How to run deedoop from source, the checks every pull request passes, and where the code lives. Contributors (and AI agents, see [CLAUDE.md](../CLAUDE.md)) also follow [CONTRIBUTING.md](../CONTRIBUTING.md) and the [secure coding rules](secure-coding.md).

## Run from source

```sh
python -m venv .venv && . .venv/bin/activate
pip install -e '.[dev]'   # also install ExifTool and ffmpeg, e.g. apt install libimage-exiftool-perl ffmpeg
DEEDOOP_CONFIG=./data DEEDOOP_MNT=/path/to/test/mnt python -m deedoop
```

## Local CI

`make ci` runs exactly what GitHub runs on every pull request, and needs only Docker:

1. **Lint and tests** in the Dockerfile's `test` stage, on the same Debian and ExifTool as the image, as a non-root user like on Unraid. Ruff includes the bandit security rules (`S`) and a list of banned functions (`TID251`) that enforce the [secure coding rules](secure-coding.md).
2. **pip-audit** of the hash-pinned `requirements.lock` (also `make audit`).
3. **Image build** (`deedoop:ci`).
4. **Trivy** scan of the image for known High and Critical vulnerabilities with a fix.
5. **Smoke test**: starts the image locked down (read-only root filesystem, no capabilities) with an empty read-only `/mnt`, loads every page, and checks the security headers, that a signed-out change is refused, that it runs as uid 99 without pip, and that the setup code is in the log.

`make check` is the quick version: ruff and pytest with the Python on your machine, no Docker. GitHub's workflow (`.github/workflows/ci.yml`) calls `make ci` too, then pushes the image on `main`; CodeQL runs on every pull request and weekly. After changing dependencies in `pyproject.toml`, run `make lock` and commit `requirements.lock`.

## Versions and the changelog

Pull requests never change the version or [CHANGELOG.md](../CHANGELOG.md), so parallel pull requests don't conflict over them. Each one that changes behaviour or the image adds one fragment, `changelog.d/<change>.md`:

```markdown
---
bump: minor
---
One sentence for the person updating: what this change gives them.

### Added

- ...
```

`bump` is `minor` for a new feature set and `patch` for a fix or a small improvement; the sections are Keep a Changelog's (Added, Changed, Deprecated, Removed, Fixed, Security). The tests and the pull request check validate every fragment (`python scripts/release.py --check`), and `--dry-run` prints the entry the next release adds.

On every push to `main`, the `release` job in `.github/workflows/ci.yml`:

1. checks out the newest `main` (one release at a time; a queued run picks up every merge that landed meanwhile),
2. runs `scripts/release.py`: the largest bump among the fragments gives the new version, written to `pyproject.toml` and `deedoop/__init__.py`; one `CHANGELOG.md` entry gets every fragment's summary with the pull request number (from the merge or squash commit), then their sections merged; the fragments are deleted; the result is committed as "Release x.y.z",
3. runs `make ci`, so the image and the footer label carry that version and commit,
4. pushes the release commit to `main`, then the image to ghcr.io as `latest` and the version.

With no fragments (a docs change, a Dependabot bump) the version stays and the image is rebuilt as before. If `main` moves while a release runs, its push is refused and the run stops; the run queued by that merge releases everything. A push made with the workflow's token starts no new run, so the release commit doesn't loop. There are no GitHub Releases or tags.

## Layout

Everything is in `deedoop/`:

- `scanners.py`: the scanner registry and its switches
- `av.py`: ffprobe and ffmpeg
- `media_index.py`: video and audio phases and groups
- `discovery.py`: disks, shares, roots
- `scanner.py`: directory walk
- `hashing.py`: partial and BLAKE3 hashes
- `imaging.py`: metadata-blind image hash, thumbnails
- `metadata.py`: ExifTool
- `archives.py`: reading zip, tar and 7z members, Takeout sidecars
- `archive_index.py`: storing members, sidecar pairing, coverage
- `similar.py`: perceptual hashes, similar pairs, review decisions
- `engine.py`: scan pipeline and grouping
- `db.py`: the SQLite index, its schema and settings
- `queries.py`: read-only queries behind the dashboard, the report and exports
- `benchmark.py`: disk and hashing benchmark and its proposal
- `worker.py`: job queue and schedule
- `plans.py`: move rules and plan previews (writes nothing)
- `changes.py`: removals and moves
- `safepath.py`: the only file changes on `/mnt`
- `limits.py`: archive limits
- `auth.py`: accounts, sessions, throttling
- `web/`: FastAPI, Jinja and htmx UI; `web/security.py` is the sign-in, CSRF and headers guard; `web/startup.py` is the page shown while the database upgrades
- `buildinfo.py`: the version, commit and build date in the footer
- `media_similar.py`: re-encoded songs and videos: fingerprints, pairs, review decisions
- `tls.py`: built-in HTTPS
- `control.py`: progress, ETA and the scan log lines
- `heartbeat.py`: progress lines and "still working" heartbeats in a running job's log (log detail in Setup)
- `applog.py`: the Log page's "deedoop itself": the latest lines of work outside any job (allowlisted modules only, SC8)
- `totals.py`: the page totals (Dashboard, disks, Duplicates tabs, Checks), saved at the end of each job that changes them; pages only read them
- `summaries.py`: previews that depend on what was asked (Organize, which marked copies would be skipped), worked out in the background and kept in memory

### Slow queries and pages

A page never runs a query that reads much of the index while you wait, and
nothing counts in the background on its own. Profile a new list or total
against a two-million-file index. A total that only jobs change goes in
`totals.COMPUTES`: the job works it out at its end, while the index is still
in memory, and pages read it with `totals.read(conn, key)` and show
`as_of(total)` (`_as_of.html`). A count that a click changes is either a
small live query that reads only what the click touches (the marked total reads
the `marks` table alone, with each mark's size kept there), or a saved total
that the click adjusts by what it changed (`totals.review_change` around a
Review decision reads only the copies of the two files and their pairs).

`tests/test_query_plans.py` enforces this: it loads every page and runs the
main buttons on a 15k-file and a 60k-file synthetic index
(`tests/bigindex.py`), counts SQLite's own steps for each request, and fails
when a request does clearly more work on the bigger index, or walks a whole big
table. Add new pages and buttons to its list. Requests still known to grow are
in `KNOWN_SLOW` with the reason; that list only shrinks.

SQLite plans with fixed statistics for the small tables (`planner.py`, written
at every start): it knows `marks`, `archives` or `jobs` are small and starts
its joins there. The big tables keep SQLite's default assumption of about a
million rows, which the queries on them were tuned for. Nothing runs
`ANALYZE`. A new table goes in `planner.STATS` (small) or
`planner.DEFAULT_SIZED` (as big as the index). Still check the plan of every
new query with `EXPLAIN QUERY PLAN`: `CROSS JOIN` or `INDEXED BY` fix an order
the planner gets wrong.

Pages get their connection from the app's `db.Pool` (`conn()` in `web/app.py`),
never from `db.connect`: with the index on a busy array disk, opening a
connection per request made a second browser wait seconds per page during a
scan. `close()` hands a pooled connection back. Background threads (counts,
the worker) open their own. To check a change against a busy disk, run the
server and a stand-in scan in a cgroup that limits reads
(`blkio.throttle.read_iops_device`) and time a second signed-in client.

## Screenshots

`python scripts/screenshots.py` rebuilds the README screenshots in `docs/images` from a demo array (a fake `/mnt` scanned with the real engine, pages rendered by Chromium through Playwright). Playwright is only needed for this script. Any pull request that changes how the UI looks refreshes them.

## Two database files

`deedoop.db` is the index; `deedoop-web.db` (next to it) holds what the web
pages write on every form or sign-in: `users`, `sessions`, `login_attempts`,
`lockouts`, `security_log` and `settings` (`db.WEB_TABLES`). `db.web(conn)`
gives the web connection that goes with an index connection (kept with it,
also in the pool); `auth.py` and `db.get_settings`/`set_settings` use it.
Never `ATTACH` the web file to a job's connection: `BEGIN IMMEDIATE` takes the
write lock of every attached file, which is what this split avoids.
