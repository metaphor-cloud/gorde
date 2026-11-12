# Getting started

gorde drives each database engine's own client to produce a restorable artifact and stores it
in a restic repository. It runs on the database host or anywhere that can reach the database,
needs no service and no state store, and a snapshot carries everything needed to restore it.

## Install

```
pipx install gorde            # or: uv tool install gorde
```

gorde needs Python 3.12 or newer. CI tests every release from 3.12 to 3.15.

The container image carries gorde on Python 3.15, restic and every client, for amd64 and arm64:

```
docker run --rm -v /etc/gorde:/etc/gorde:ro ghcr.io/metaphor-cloud/gorde doctor
```

Install restic (>= 0.14) and the client tools for your engines: `pg_dump`/`pg_restore`/`psql`
(PostgreSQL), `mysqldump`/`mysql` or the MariaDB equivalents, `sqlcmd` (SQL Server). SQLite
needs nothing. The container image above ships all of them; see `Dockerfile`.

## A first job

`gorde.yaml`:

```yaml
sources:
  app:
    engine: postgres
    host: db.internal
    user: backup
    password: env:PGBACKUP_PASSWORD
    databases: [app, billing]

repositories:
  main:
    url: s3:s3.eu-central-1.amazonaws.com/acme-backups/db
    password: file:/etc/gorde/repo.key
    env:
      AWS_ACCESS_KEY_ID: env:AWS_ACCESS_KEY_ID
      AWS_SECRET_ACCESS_KEY: env:AWS_SECRET_ACCESS_KEY

jobs:
  nightly:
    source: app
    repository: main
    retention: {keep_daily: 7, keep_weekly: 4, keep_monthly: 12}
```

Secrets are references (`env:`, `file:`, `exec:`, `keyring:`); an inline value works but is
logged as a warning. No credential ever reaches a command line.

```
gorde doctor              # tools, versions, repository, staging space, permissions
gorde init nightly        # create the repository once
gorde plan nightly        # what a run would do, no side effects
gorde run nightly         # back up
gorde snapshots --manifest
gorde verify nightly      # sha256 + engine-level check of the latest snapshot
gorde restore nightly --target-host db-restore.internal
```

Exit codes: `0` ok, `1` config/usage, `2` source, `3` repository, `4` verification failed,
`5` partial, `10` lock held, `11` preflight failed, `130` interrupted.

## Three schedules, not one

- `gorde run <job>`: the backup itself. Nightly, or whatever your recovery point objective is.
- `gorde prune <job>`: retention. Separate because `restic forget --prune` takes an exclusive
  repository lock, and because prune refuses unless a newer snapshot passed verification.
- `gorde verify <job> --restore`: proof by actual restore into a throwaway target. Weekly is a
  reasonable default; it needs a container runtime or a scratch instance and time a backup
  window does not have.

Examples in `deploy/`: systemd units and cron lines for all three, plus `restic check`.

## Logs

Structured JSON on stderr when not on a TTY (`--log-format json` to force it). Every line has
`level`, `message`, `ts`, the bound `job`/`source`/`run_id`, and a `data` payload. Every reject,
retry, fallback or fail-closed path carries a `data.reason` code you can group on.
