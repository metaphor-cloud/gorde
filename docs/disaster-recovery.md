# Disaster recovery runbook

Scenario: the machine that took the backups is gone. You have the storage bucket (or path) and
the repository key. Nothing else.

This runbook is executed by `tests/test_runbook.py` on every CI run against a fresh state
directory. If it does not work, the runbook is the bug.

## 1. A machine with the clients

Any host with Python 3.12 or newer, restic, and the client tools for the engine you are restoring
(`pg_restore`/`psql`, `mysql`, `sqlcmd`). The container image has all of them:

```
docker run --rm -it -v $PWD:/work -w /work ghcr.io/metaphor-cloud/gorde:latest sh
```

```
pipx install gorde
```

## 2. A minimal config

Only the repository and the restore target are needed. No job that took the backups has to be
recreated exactly; the job name is just a filter on the snapshots.

```yaml
# recover.yaml
repositories:
  main:
    url: s3:s3.eu-central-1.amazonaws.com/acme-backups/db
    password: file:./repo.key
    env:
      AWS_ACCESS_KEY_ID: env:AWS_ACCESS_KEY_ID
      AWS_SECRET_ACCESS_KEY: env:AWS_SECRET_ACCESS_KEY
sources:
  target:
    engine: postgres            # the engine the snapshots were taken from
    host: new-db.internal
    user: postgres
    password: env:PGPASSWORD_NEW
jobs:
  nightly:                       # the job name used when the backups were taken
    source: target
    repository: main
```

## 3. See what is there

```
gorde -c recover.yaml doctor
gorde -c recover.yaml snapshots --manifest
```

`doctor` must show the repository as reachable and initialized. It may exit 11 because the
restore target does not exist yet (a SQLite file, a database host that is still being built);
that is expected here. Every snapshot lists its job, engine, databases, dump format,
consistency method and verification level. Pick one by id, or use `latest`.

## 4. Restore

```
gorde -c recover.yaml restore nightly --snapshot latest --dry-run
gorde -c recover.yaml restore nightly --snapshot latest
```

`--dry-run` prints the exact client commands. Without `--force` the restore refuses to touch an
existing database. Restore a single database with `--database app`, or under another name with
`--database app --target-database app_restored`.

Point in time (when base + log jobs existed):

```
gorde -c recover.yaml restore pg-base --at 2026-09-04T02:30:00Z --target-path /var/lib/postgresql/17/restored
```

## 5. Prove it

```
gorde -c recover.yaml verify nightly --restore
```

Restores into a throwaway target and compares object inventory and row counts against the
manifest. Exit 0 means the backup is what it says it is.

## Per engine

- PostgreSQL: roles come from the `globals` artifact and are created first; a database that
  already exists is refused without `--force`. Point-in-time restores produce a data directory;
  start it with `pg_ctl -D <dir> start`, it replays to the target and promotes.
- MySQL / MariaDB: the database is created with the original charset and collation, then the
  dump is loaded. Renamed restores keep the original schema name inside views and routines.
- SQL Server: the restore runs on the server, so the fetched `.bak` must be visible to it; pass
  `--target-option server_staging_path=<server's view>` when it differs from gorde's path.
- SQLite: `--target-path` names the file; a stale `-wal`/`-shm` next to it is removed first.
