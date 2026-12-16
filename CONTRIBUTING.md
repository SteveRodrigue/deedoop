# Contributing to deedoop

Thanks for helping. A few things keep deedoop safe for people's backups.

## Before you push

```sh
make check   # ruff (with the security rules) and pytest, on this machine
make ci      # the full run GitHub does: tests in Docker, pip-audit, image build, Trivy, smoke test
```

`make ci` needs only Docker. A pull request is merged only when it passes.
See [docs/development.md](docs/development.md) for running from source and what
`make ci` checks.

## Changelog and version

A pull request that changes behaviour adds a changelog fragment in
[changelog.d/](changelog.d/README.md) and leaves the version and
[CHANGELOG.md](CHANGELOG.md) alone: both are written when it is merged. Ideas
for later go in [ROADMAP.md](ROADMAP.md).

## Safe first

deedoop runs next to everything else on a home server. Safety comes before
speed:

- RAM, CPU, disk I/O and disk space stay bounded, with limits that do not grow
  with the index. The index and its temporary files never go to RAM (`/tmp`).
- Starting the container does nothing heavy. Upgrades are batched and
  resumable.
- Background work is paced, stoppable, and gives way to other containers.
- No tricks to look faster: make queries read less instead.
- Don't replace or copy what Unraid already does (dashboard, file manager,
  Docker logs, scheduler, notifications, disk health): use it or link to it.
- A pull request that adds work states its worst-case memory, CPU, I/O, disk
  space and time on a big index (about 2M files) on an array disk.

## Gentle on the server, always

2026-12-16, after the 0.46.0 upgrade copied 7 GB of the index at full
speed and a user's whole server stopped answering: every design, plan and change
must make sure deedoop cannot starve the server, and limit the damage if it
ever could, the way gentle scans do.

- Pacing must hold on a typical Unraid setup: `/config` through `/mnt/user` (FUSE),
  where the share layer does the disk I/O for deedoop. `indexpace.py` counts
  read/write calls as well as the disk's counters, and waits while the whole
  server is strained (kernel pressure figures, `wait_for_calm`). Call
  `wait_for_calm(force=True)` before any step SQLite cannot pause.
- Every heavy task is paced, not only scans: upgrades, the compactor, group
  and pair rebuilds, saved totals, anything that reads or writes much of the
  index. Work connections from `db.connect` are paced by `indexpace.py`
  (the drive's busy target from Setup, stepping aside for other programs,
  writes paid for as they are made); never open the index another way, pass
  `paced=False` (the web pages' pool only), or replace a connection's
  progress handler. `tests/test_indexpace.py` fails if anything does.
- No step SQLite cannot pause may be big: a `DROP` of a large table or index,
  a full `VACUUM`, a `CREATE INDEX` over millions of rows in one transaction,
  or a checkpoint of a huge write-ahead log each hit the disk at full speed.
  Split them (one index at a time, ranges per transaction) and say in the pull
  request how big the largest one is.
- Upgrades run at the lowest CPU and disk priority, in batches that commit,
  and resume from any point.
- Every plan and pull request says how its heavy work is paced and what its
  worst-case load is (memory, CPU, disk reads and writes, disk space, time) on
  the reference setup: about 2M files plus 8M inside archives, a 13 GB index on an
  array disk, no cache pool, 12 GB RAM.

## Frugal with the database

The index is a large SQLite file, often on a spinning array disk where every
cold read is a seek and every write also updates parity:

- Read only what the screen or job needs; never recount, regroup or rebuild
  what did not change. Adjust saved totals by what a change touched.
- Write only what changed, in batches; no per-click or per-poll writes.
- Polls read nothing from the index unless the answer can have changed, and
  stop when nothing runs or the tab is hidden.
- A pull request that adds repeated work says how often it runs and roughly
  how many rows it reads and writes each time.

## Security rules

Read [docs/secure-coding.md](docs/secure-coding.md). In short:

1. **SC1** Changes are `POST`, behind the sign-in and CSRF guard; `GET` never writes.
2. **SC2** Files on `/mnt` only through `deedoop.safepath`.
3. **SC3** No shell; ExifTool gets checked arguments only.
4. **SC4** Archives are read, never extracted, within `deedoop.limits`.
5. **SC5** SQL takes `?` parameters.
6. **SC6** Templates escape; no inline scripts.
7. **SC7** Every input typed and bounded; redirects local only.
8. **SC8** No secrets in logs, URLs or the database in plain form.
9. **SC9** New dependencies are justified, hash-pinned (`make lock`) and audited.
10. **SC10** Every security control has a test.

The pull request template has a checklist for these.

## Dependencies

Edit `pyproject.toml`, then run `make lock` to regenerate `requirements.lock`
with hashes, and commit both.

## Reporting a vulnerability

See [SECURITY.md](SECURITY.md). Please don't open a public issue.
