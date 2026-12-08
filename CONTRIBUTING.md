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
